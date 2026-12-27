###############################################################################
#  Playback Track — Non-interrupting Broadcast Scheduler with Priority Queue
#
#  Coordinates automatic product pitch playlists and live viewer comments:
#    - Never interrupts an in-progress product pitch (except P0 emergency).
#    - Queues viewer comments in a Priority Queue (P1 HOT > P2 NORMAL).
#    - Replies to queued comments right after the current speech completes.
#    - Enforces fairness (max_comments_per_cycle), TTL expiry, and dedup.
###############################################################################

import heapq
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
import requests

from llm import generate_comment_reply, paraphrase_product_script
from products import get_product_by_code, get_sample_products
from utils.logger import logger


# Priority levels (lower number = higher priority)
PRIORITY_EMERGENCY = 0
PRIORITY_COMMENT_HOT = 1
PRIORITY_COMMENT_NORMAL = 2
PRIORITY_PRODUCT = 3

PRIORITY_LABELS = {
    PRIORITY_EMERGENCY: "P0_EMERGENCY",
    PRIORITY_COMMENT_HOT: "P1_HOT",
    PRIORITY_COMMENT_NORMAL: "P2_NORMAL",
    PRIORITY_PRODUCT: "P3_PRODUCT",
}

_HOT_COMMENT_PATTERNS = (
    r"\bmã\s*\d+",
    r"\b00[1-9]\b",
    r"\bgiá\b",
    r"bao nhiêu",
    r"\bsize\b",
    r"\bmàu\b",
    r"\bmua\b",
    r"\bchốt\b",
    r"đặt hàng",
    r"\bship\b",
    r"giao hàng",
    r"bảo hành",
    r"còn hàng",
    r"tư vấn",
    r"khuyến mãi",
    r"giảm giá",
)
_HOT_COMMENT_RE = re.compile("|".join(_HOT_COMMENT_PATTERNS), re.IGNORECASE)


_PRODUCT_CODE_RE = re.compile(r"(?:mã\s*0*([1-9]\d{0,2})\b|\b(00[1-9])\b)", re.IGNORECASE)
_SIZE_TOKEN_RE = re.compile(r"\b(?:size\s*)?(xs|2xl|3xl|xxl|xl|s|m|l)\b", re.IGNORECASE)

_EMBED_SESSION = requests.Session()
_EMBED_WARNED = False


def _ollama_root_url() -> str:
    explicit = (os.getenv("OLLAMA_EMBED_URL") or "").strip()
    if explicit:
        return explicit.rstrip("/")
    base = (os.getenv("OLLAMA_BASE_URL") or os.getenv("LLM_BASE_URL") or "http://127.0.0.1:11434").strip()
    base = re.sub(r"/v1/?$", "", base, flags=re.IGNORECASE)
    return base.rstrip("/")


def _extract_product_codes(text: str) -> set[str]:
    """Layer 1 Entity Guard: extract normalized 3-digit product codes (e.g. '001')."""
    codes: set[str] = set()
    for m in _PRODUCT_CODE_RE.finditer(text or ""):
        raw = m.group(1) or m.group(2)
        if raw:
            codes.add(raw.zfill(3))
    return codes


def _extract_size_tokens(text: str) -> set[str]:
    """Layer 1 Entity Guard: extract explicit garment sizes when mentioned."""
    # Only match sizes when 'size' is mentioned or standalone standard size tokens appear
    low = (text or "").lower()
    if "size" not in low and not re.search(r"\b(xs|2xl|3xl|xxl|xl)\b", low):
        return set()
    sizes: set[str] = set()
    for m in _SIZE_TOKEN_RE.finditer(low):
        tok = m.group(1).upper()
        if tok == "XXL":
            tok = "2XL"
        sizes.add(tok)
    return sizes


def _entities_compatible(codes_a: set[str], codes_b: set[str], sizes_a: set[str], sizes_b: set[str]) -> bool:
    """Layer 1 Guardrail: forbid merging comments that refer to different product codes or different sizes."""
    if codes_a != codes_b:
        return False
    if sizes_a != sizes_b:
        return False
    return True


def get_ollama_embedding(text: str, timeout: float = 2.0) -> Optional[np.ndarray]:
    """Layer 2: fetch L2-normalized embedding vector directly from Ollama (/api/embed -> fallback /api/embeddings)."""
    global _EMBED_WARNED
    model = (os.getenv("OLLAMA_EMBED_MODEL") or "bge-m3").strip()
    if not model or model.lower() in ("none", "off", "disabled"):
        return None
    root = _ollama_root_url()
    vec = None
    try:
        r = _EMBED_SESSION.post(
            f"{root}/api/embed",
            json={"model": model, "input": text},
            timeout=timeout,
        )
        if r.status_code == 200:
            data = r.json()
            embs = data.get("embeddings")
            if isinstance(embs, list) and embs and isinstance(embs[0], list):
                vec = np.asarray(embs[0], dtype=np.float32)
        elif r.status_code == 404:
            # Older Ollama fallback: POST /api/embeddings
            r2 = _EMBED_SESSION.post(
                f"{root}/api/embeddings",
                json={"model": model, "prompt": text},
                timeout=timeout,
            )
            if r2.status_code == 200:
                emb = r2.json().get("embedding")
                if isinstance(emb, list) and emb:
                    vec = np.asarray(emb, dtype=np.float32)
        elif not _EMBED_WARNED:
            logger.warning(
                "Ollama embedding HTTP %s (model=%s at %s). Run `ollama pull %s` to enable semantic dedup.",
                r.status_code, model, root, model,
            )
            _EMBED_WARNED = True
    except Exception as e:
        if not _EMBED_WARNED:
            logger.warning("Ollama embedding unavailable (%s); falling back to exact normalized match.", e)
            _EMBED_WARNED = True
        return None

    if vec is None or vec.size == 0:
        return None
    norm = float(np.linalg.norm(vec))
    if norm <= 1e-8 or not np.isfinite(norm):
        return None
    return vec / norm


def cosine_similarity(v1: Optional[np.ndarray], v2: Optional[np.ndarray]) -> float:
    """Cosine similarity for pre-normalized vectors (returns 0.0 on shape mismatch or None)."""
    if v1 is None or v2 is None or v1.shape != v2.shape:
        return 0.0
    return float(np.dot(v1, v2))


def classify_comment_priority(text: str) -> int:
    """Fast keyword classifier: purchase/product intent -> P1 HOT, else P2 NORMAL."""
    if _HOT_COMMENT_RE.search(text or ""):
        return PRIORITY_COMMENT_HOT
    return PRIORITY_COMMENT_NORMAL


def _normalize_comment_key(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


@dataclass
class TrackItem:
    id: str
    item_type: str  # "product" | "comment" | "emergency"
    priority: int
    created_at: float
    text: str
    username: str = ""
    product_code: str = ""
    count: int = 1
    script: str = ""
    action_tag: str = ""
    audiotype: Optional[int] = None
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    entity_codes: set[str] = field(default_factory=set, repr=False)
    entity_sizes: set[str] = field(default_factory=set, repr=False)
    embedding: Optional[np.ndarray] = field(default=None, repr=False)
    merged_variants: list[str] = field(default_factory=list)
    last_similarity: Optional[float] = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "type": self.item_type,
            "priority": self.priority,
            "priority_label": PRIORITY_LABELS.get(self.priority, f"P{self.priority}"),
            "created_at": round(self.created_at, 3),
            "age_sec": round(max(0.0, time.time() - self.created_at), 1),
            "text": self.text,
            "username": self.username,
            "product_code": self.product_code,
            "entity_codes": sorted(self.entity_codes),
            "count": self.count,
            "merged_variants": list(self.merged_variants),
            "last_similarity": round(self.last_similarity, 4) if self.last_similarity is not None else None,
            "script": self.script,
            "action_tag": self.action_tag,
            "audiotype": self.audiotype,
            "started_at": round(self.started_at, 3) if self.started_at else None,
            "finished_at": round(self.finished_at, 3) if self.finished_at else None,
        }


class PlaybackTrack:
    """Per-session broadcast scheduler managing a product loop + comment priority queue."""

    def __init__(
        self,
        sessionid: str,
        avatar_session,
        opt,
        product_codes: Optional[list[str]] = None,
        temperature: float = 0.4,
        use_llm: bool = True,
        max_comments_per_cycle: int = 2,
        comment_ttl: float = 60.0,
        pause_between_items: float = 0.8,
    ):
        self.sessionid = sessionid
        self.avatar_session = avatar_session
        self.opt = opt
        self.temperature = max(0.3, min(0.5, float(temperature)))
        self.use_llm = bool(use_llm)
        self.max_comments_per_cycle = max(1, int(max_comments_per_cycle))
        self.comment_ttl = max(5.0, float(comment_ttl))
        self.pause_between_items = max(0.1, float(pause_between_items))
        self.cosine_threshold = float(os.getenv("COMMENT_COSINE_THRESHOLD", "0.82"))

        all_products = get_sample_products()
        if product_codes:
            selected = []
            for c in product_codes:
                p = get_product_by_code(str(c).strip())
                if p:
                    selected.append(p)
            self.playlist = selected or all_products
        else:
            self.playlist = all_products

        self._playlist_idx = 0
        self._last_product: Optional[dict] = self.playlist[0] if self.playlist else None
        self._comments_since_product = 0

        self._lock = threading.Lock()
        self._wakeup = threading.Event()
        self._stop_event = threading.Event()
        self._heap: list[tuple[int, int, TrackItem]] = []
        self._seq = 0

        self._running = False
        self._current_item: Optional[TrackItem] = None
        self._history: list[dict] = []
        self._stats = {
            "products_spoken": 0,
            "comments_replied": 0,
            "comments_enqueued": 0,
            "comments_merged": 0,
            "dropped_expired": 0,
        }
        self._worker_thread: Optional[threading.Thread] = None

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._stop_event.clear()
            self._worker_thread = threading.Thread(
                target=self._run_loop,
                name=f"playback-track-{self.sessionid[:8]}",
                daemon=True,
            )
            self._worker_thread.start()
        self._wakeup.set()
        logger.info(
            "PlaybackTrack started for session=%s (playlist=%d products, max_comments_per_cycle=%d)",
            self.sessionid,
            len(self.playlist),
            self.max_comments_per_cycle,
        )

    def stop(self, interrupt: bool = False) -> None:
        with self._lock:
            self._running = False
            self._stop_event.set()
        self._wakeup.set()
        if interrupt and self.avatar_session is not None:
            try:
                self.avatar_session.flush_talk()
            except Exception:
                pass
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=3.0)
        logger.info("PlaybackTrack stopped for session=%s", self.sessionid)

    def enqueue_comment(
        self,
        text: str,
        username: str = "",
        priority: Optional[int] = None,
    ) -> tuple[TrackItem, bool, dict]:
        """Push a viewer comment into the Priority Queue (never interrupts current speech unless P0).

        2-layer semantic deduplication:
          - Layer 1 (Entity Guard): comments referencing different product codes (e.g. 001 vs 002)
            or different garment sizes (e.g. M vs XL) are NEVER merged.
          - Layer 2 (Ollama Embedding Cosine): if normalized text matches OR cosine similarity >= threshold,
            coalesce into the existing queued item.

        Returns (TrackItem, was_merged, merge_info).
        """
        clean_text = (text or "").strip()
        if not clean_text:
            raise ValueError("Comment text is required")

        if priority is None:
            prio = classify_comment_priority(clean_text)
        else:
            prio = max(PRIORITY_EMERGENCY, min(PRIORITY_COMMENT_NORMAL, int(priority)))

        norm_key = _normalize_comment_key(clean_text)
        entity_codes = _extract_product_codes(clean_text)
        entity_sizes = _extract_size_tokens(clean_text)

        # Fetch Ollama embedding OUTSIDE the lock so network I/O never stalls the queue
        embedding = None if prio == PRIORITY_EMERGENCY else get_ollama_embedding(clean_text)
        now = time.time()

        with self._lock:
            if prio != PRIORITY_EMERGENCY:
                best_existing: Optional[TrackItem] = None
                best_sim = -1.0
                merge_method = ""

                for _, _, existing in self._heap:
                    if existing.item_type != "comment":
                        continue
                    # Layer 1: Entity Guard (strictly separate different product codes / sizes)
                    if not _entities_compatible(entity_codes, existing.entity_codes, entity_sizes, existing.entity_sizes):
                        continue

                    # Fast path: exact normalized match
                    if _normalize_comment_key(existing.text) == norm_key:
                        best_existing = existing
                        best_sim = 1.0
                        merge_method = "exact"
                        break

                    # Layer 2: Vector Cosine Similarity via Ollama Embedding
                    if embedding is not None and existing.embedding is not None:
                        sim = cosine_similarity(embedding, existing.embedding)
                        if sim >= self.cosine_threshold and sim > best_sim:
                            best_existing = existing
                            best_sim = sim
                            merge_method = "cosine"

                if best_existing is not None:
                    best_existing.count += 1
                    best_existing.created_at = now
                    best_existing.last_similarity = best_sim
                    if clean_text not in best_existing.merged_variants and clean_text != best_existing.text:
                        best_existing.merged_variants = (best_existing.merged_variants + [clean_text])[:3]
                    if prio < best_existing.priority:
                        best_existing.priority = prio
                    self._stats["comments_merged"] += 1
                    return best_existing, True, {
                        "method": merge_method,
                        "similarity": round(best_sim, 4),
                    }

            self._seq += 1
            item = TrackItem(
                id=uuid.uuid4().hex[:10],
                item_type="emergency" if prio == PRIORITY_EMERGENCY else "comment",
                priority=prio,
                created_at=now,
                text=clean_text,
                username=(username or "").strip(),
                entity_codes=entity_codes,
                entity_sizes=entity_sizes,
                embedding=embedding,
            )
            heapq.heappush(self._heap, (prio, self._seq, item))
            self._stats["comments_enqueued"] += 1

        # Only P0 emergency interrupts an ongoing item immediately
        if prio == PRIORITY_EMERGENCY and self.avatar_session is not None:
            try:
                self.avatar_session.flush_talk()
            except Exception:
                pass

        self._wakeup.set()
        return item, False, {"method": "new", "similarity": None}

    def _pop_next_comment_locked(self) -> Optional[TrackItem]:
        """Pop the highest-priority non-expired comment from the heap (caller holds self._lock)."""
        now = time.time()
        while self._heap:
            prio, _, item = heapq.heappop(self._heap)
            if prio != PRIORITY_EMERGENCY and (now - item.created_at) > self.comment_ttl:
                self._stats["dropped_expired"] += 1
                logger.info("PlaybackTrack expired stale comment (%ds old): %s", int(now - item.created_at), item.text[:60])
                continue
            return item
        return None

    def _select_next_item(self) -> Optional[TrackItem]:
        """Choose next item respecting priority + fairness (anti-starvation for products)."""
        with self._lock:
            # Always pop P0 emergency first
            if self._heap and self._heap[0][0] == PRIORITY_EMERGENCY:
                return self._pop_next_comment_locked()

            # Allow comments if queue has items AND we haven't exceeded max_comments_per_cycle
            if self._heap and (
                not self.playlist or self._comments_since_product < self.max_comments_per_cycle
            ):
                comment = self._pop_next_comment_locked()
                if comment is not None:
                    self._comments_since_product += 1
                    return comment

            # Otherwise pitch the next product in the playlist
            if self.playlist:
                product = self.playlist[self._playlist_idx % len(self.playlist)]
                self._playlist_idx = (self._playlist_idx + 1) % len(self.playlist)
                self._last_product = product
                self._comments_since_product = 0
                return TrackItem(
                    id=uuid.uuid4().hex[:10],
                    item_type="product",
                    priority=PRIORITY_PRODUCT,
                    created_at=time.time(),
                    text=f"[{product['code']}] {product['name']} ({product['price_display']})",
                    product_code=product["code"],
                    audiotype=int(product.get("action_audiotype") or 4),
                    action_tag="EXPLAIN",
                )

            # Fallback if playlist is empty: drain any remaining comment
            return self._pop_next_comment_locked()

    def _is_avatar_busy(self) -> bool:
        sess = self.avatar_session
        if sess is None:
            return False
        if hasattr(sess, "is_speaking") and sess.is_speaking():
            return True
        if hasattr(sess, "_has_pending_speech") and sess._has_pending_speech():
            return True
        return False

    def _wait_until_speech_done(self) -> None:
        """Wait for the avatar to start speaking and finish completely (Safe Yield Point)."""
        # Phase 1: briefly wait for TTS/ASR to pick up the text (up to 6s)
        start_deadline = time.perf_counter() + 6.0
        saw_busy = False
        while not self._stop_event.is_set() and time.perf_counter() < start_deadline:
            if self._is_avatar_busy():
                saw_busy = True
                break
            time.sleep(0.05)

        if not saw_busy:
            return

        # Phase 2: wait until speaking AND all TTS/ASR queues are completely drained
        quiet_since: Optional[float] = None
        while not self._stop_event.is_set():
            if self._is_avatar_busy():
                quiet_since = None
            else:
                if quiet_since is None:
                    quiet_since = time.perf_counter()
                elif time.perf_counter() - quiet_since >= 0.35:
                    break
            time.sleep(0.08)

    def _dispatch_item(self, item: TrackItem) -> None:
        sess = self.avatar_session
        if sess is None or self._stop_event.is_set():
            return

        if item.item_type == "product":
            product = get_product_by_code(item.product_code) or self._last_product
            if not product:
                return
            if self.use_llm:
                gen = paraphrase_product_script(product, self.opt, temperature=self.temperature)
                script = gen["script"]
            else:
                script = str(product.get("base_script") or "").strip()
            item.script = script
            item.started_at = time.time()

            if self._stop_event.is_set():
                return
            if item.audiotype and hasattr(sess, "set_custom_state"):
                sess.set_custom_state(item.audiotype, speak_voice_text=False)
            sess.put_msg_txt(script, {"track_item_id": item.id, "track_type": "product"})
            with self._lock:
                self._stats["products_spoken"] += 1

        elif item.item_type in ("comment", "emergency"):
            if item.item_type == "emergency":
                item.script = item.text
                item.action_tag = "NONE"
                item.audiotype = None
            else:
                comment_prompt = item.text
                if item.count > 1:
                    variants_note = (
                        f" (các câu tương tự: {'; '.join(item.merged_variants)})"
                        if item.merged_variants
                        else ""
                    )
                    comment_prompt = f"({item.count} khách cùng hỏi) {item.text}{variants_note}"
                avatar_id = getattr(getattr(sess, "opt", None), "avatar_id", "")
                reply = generate_comment_reply(
                    comment_text=comment_prompt,
                    opt=self.opt,
                    username=item.username,
                    products=self.playlist,
                    current_product=self._last_product,
                    avatar_id=avatar_id,
                )
                item.script = reply["text"]
                item.action_tag = reply["tag"]
                item.audiotype = reply["audiotype"]

            item.started_at = time.time()
            if self._stop_event.is_set():
                return
            if item.audiotype and hasattr(sess, "set_custom_state"):
                sess.set_custom_state(item.audiotype, speak_voice_text=False)
            sess.put_msg_txt(item.script, {"track_item_id": item.id, "track_type": item.item_type})
            with self._lock:
                self._stats["comments_replied"] += 1

        # Never interrupt: wait until this item finishes completely
        self._wait_until_speech_done()
        item.finished_at = time.time()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            # Wait if avatar is already speaking something from before track started
            if self._is_avatar_busy():
                self._wait_until_speech_done()
                if self._stop_event.is_set():
                    break

            item = self._select_next_item()
            if item is None:
                self._wakeup.wait(timeout=0.5)
                self._wakeup.clear()
                continue

            with self._lock:
                self._current_item = item

            try:
                self._dispatch_item(item)
            except Exception:
                logger.exception("PlaybackTrack dispatch error")
            finally:
                with self._lock:
                    self._current_item = None
                    self._history.insert(0, item.to_dict())
                    self._history = self._history[:8]

            # Natural pause between consecutive items
            if not self._stop_event.is_set():
                self._stop_event.wait(timeout=self.pause_between_items)

    def get_status(self) -> dict:
        with self._lock:
            now = time.time()
            ordered_queue = [
                item.to_dict()
                for prio, _, item in sorted(self._heap, key=lambda x: (x[0], x[1]))
                if prio == PRIORITY_EMERGENCY or (now - item.created_at) <= self.comment_ttl
            ]
            next_product = (
                self.playlist[self._playlist_idx % len(self.playlist)]["code"]
                if self.playlist
                else None
            )
            return {
                "sessionid": self.sessionid,
                "running": self._running,
                "current_item": self._current_item.to_dict() if self._current_item else None,
                "queue": ordered_queue,
                "queue_size": len(ordered_queue),
                "next_product_code": next_product,
                "playlist_codes": [p["code"] for p in self.playlist],
                "comments_since_product": self._comments_since_product,
                "max_comments_per_cycle": self.max_comments_per_cycle,
                "comment_ttl": self.comment_ttl,
                "stats": dict(self._stats),
                "history": list(self._history),
            }


class PlaybackTrackManager:
    """Manages one PlaybackTrack per active avatar session."""

    def __init__(self):
        self._lock = threading.Lock()
        self._tracks: dict[str, PlaybackTrack] = {}

    def start_track(self, sessionid: str, avatar_session, opt, **kwargs) -> PlaybackTrack:
        with self._lock:
            old = self._tracks.pop(sessionid, None)
        if old is not None:
            old.stop(interrupt=False)

        track = PlaybackTrack(sessionid=sessionid, avatar_session=avatar_session, opt=opt, **kwargs)
        with self._lock:
            self._tracks[sessionid] = track
        track.start()
        return track

    def stop_track(self, sessionid: str, interrupt: bool = False) -> bool:
        with self._lock:
            track = self._tracks.pop(sessionid, None)
        if track is None:
            return False
        track.stop(interrupt=interrupt)
        return True

    def get_track(self, sessionid: str) -> Optional[PlaybackTrack]:
        with self._lock:
            return self._tracks.get(sessionid)

    def get_or_create_comment_track(self, sessionid: str, avatar_session, opt) -> PlaybackTrack:
        """If comments arrive before /api/track/start, create a comment-only queue track."""
        with self._lock:
            track = self._tracks.get(sessionid)
            if track is not None:
                return track
        track = PlaybackTrack(
            sessionid=sessionid,
            avatar_session=avatar_session,
            opt=opt,
            product_codes=[],
        )
        track.playlist = []
        with self._lock:
            self._tracks[sessionid] = track
        track.start()
        return track


playback_track_manager = PlaybackTrackManager()

