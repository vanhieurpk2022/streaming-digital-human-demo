###############################################################################
#  Server Routes — API routes with unified exception handling
###############################################################################

import json
import asyncio
import threading
from aiohttp import web

from utils.logger import logger


# ─── Route Helper Functions ────────────────────────────────────────────────

def json_ok(data=None):
    """Return a success JSON response"""
    body = {"code": 0, "msg": "ok"}
    if data is not None:
        body["data"] = data
    return web.Response(
        content_type="application/json",
        text=json.dumps(body),
    )


def json_error(msg: str, code: int = -1):
    """Return an error JSON response"""
    return web.Response(
        content_type="application/json",
        text=json.dumps({"code": code, "msg": str(msg)}),
    )


from server import admin_db
from server.session_manager import session_manager, MaxSessionError
from server.avatar_routes import setup_avatar_routes
from server.rtc_manager import build_ice_servers_spec
from server.playback_track import playback_track_manager, PRIORITY_LABELS
from products import get_sample_products, get_product_by_code
from llm import paraphrase_product_script

def get_session(request, sessionid: str):
    """Get session instance from app"""
    return session_manager.get_session(sessionid)


# Decoding/resampling uploaded audio is CPU-intensive; offload to default thread pool to avoid blocking the event loop
# (shared by WebRTC signaling and all sessions); serialized per session, parallel across sessions
_humanaudio_lock_guard = threading.Lock()


def _get_humanaudio_lock(avatar_session):
    """Uploads within the same session must be serialized (chunks cannot interleave); different sessions can run in parallel"""
    lock = getattr(avatar_session, '_humanaudio_lock', None)
    if lock is None:
        with _humanaudio_lock_guard:
            lock = getattr(avatar_session, '_humanaudio_lock', None)
            if lock is None:
                lock = threading.Lock()
                avatar_session._humanaudio_lock = lock
    return lock


def _put_audio_file_serialized(avatar_session, filebytes, datainfo):
    with _get_humanaudio_lock(avatar_session):
        avatar_session.put_audio_file(filebytes, datainfo)


# ─── Route Handlers ────────────────────────────────────────────────────────

async def human(request):
    """Text input (echo/chat mode), supporting voice/emotion parameters"""
    try:
        params: dict = await request.json()

        sessionid: str = params.get('sessionid', '')
        avatar_session = get_session(request, sessionid)
        if avatar_session is None:
            return json_error("session not found")

        if params.get('interrupt'):
            avatar_session.flush_talk()

        datainfo = {}
        if params.get('tts'):  # Pass through tts params (voice, emotion, etc.)
            datainfo['tts'] = params.get('tts')

        if params['type'] == 'echo':
            avatar_session.put_msg_txt(params['text'], datainfo)
        elif params['type'] == 'chat':
            llm_response = request.app.get("llm_response")
            if llm_response:
                asyncio.get_event_loop().run_in_executor(
                    None, llm_response, params['text'], avatar_session, datainfo
                )

        return json_ok()
    except Exception as e:
        logger.exception('human route exception:')
        return json_error(str(e))


async def interrupt_talk(request):
    """Interrupt current speech"""
    try:
        params = await request.json()
        sessionid = params.get('sessionid', '')
        avatar_session = get_session(request, sessionid)
        if avatar_session is None:
            return json_error("session not found")
        avatar_session.flush_talk()
        return json_ok()
    except Exception as e:
        logger.exception('interrupt_talk exception:')
        return json_error(str(e))


async def humanaudio(request):
    """Upload audio file"""
    try:
        form = await request.post()
        sessionid = str(form.get('sessionid', ''))
        fileobj = form["file"]
        filebytes = fileobj.file.read()

        datainfo = {}

        avatar_session = get_session(request, sessionid)
        if avatar_session is None:
            return json_error("session not found")
        # Decoding/resampling duration scales with audio length; offload to default thread pool to avoid blocking the event loop;
        # serialized per session, parallel across sessions
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, _put_audio_file_serialized, avatar_session, filebytes, datainfo)
        return json_ok()
    except Exception as e:
        logger.exception('humanaudio exception:')
        return json_error(str(e))


async def set_audiotype(request):
    """Set custom state (motion choreography)"""
    try:
        params = await request.json()
        sessionid = params.get('sessionid', '')
        avatar_session = get_session(request, sessionid)
        if avatar_session is None:
            return json_error("session not found")
        avatar_session.set_custom_state(params['audiotype'])
        return json_ok()
    except Exception as e:
        logger.exception('set_audiotype exception:')
        return json_error(str(e))


async def record(request):
    """Recording control"""
    try:
        params = await request.json()
        sessionid = params.get('sessionid', '')
        avatar_session = get_session(request, sessionid)
        if avatar_session is None:
            return json_error("session not found")
        if params['type'] == 'start_record':
            avatar_session.start_recording()
        elif params['type'] == 'end_record':
            avatar_session.stop_recording()
        return json_ok()
    except Exception as e:
        logger.exception('record exception:')
        return json_error(str(e))


async def is_speaking(request):
    """Query whether currently speaking"""
    params = await request.json()
    sessionid = params.get('sessionid', '')
    avatar_session = get_session(request, sessionid)
    if avatar_session is None:
        return json_error("session not found")
    return json_ok(data=avatar_session.is_speaking())

async def sse_handler(request):
    """SSE event stream pushing server state updates to clients"""
    sessionid = request.query.get('sessionid', '')
    avatar_session = session_manager.get_session(sessionid)
    if avatar_session is None:
        return json_error("session not found")

    response = web.StreamResponse(
        status=200,
        reason='OK',
        headers={
            'Content-Type': 'text/event-stream',
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
            'Access-Control-Allow-Origin': '*',
        }
    )
    await response.prepare(request)

    import queue
    msgqueue = queue.Queue()
    avatar_session.add_msgqueue(msgqueue)

    try:
        while True:
            try:
                msg = msgqueue.get_nowait()
                await response.write(f"data: {msg}\n\n".encode('utf-8'))
            except queue.Empty:
                await asyncio.sleep(0.01)
    except (asyncio.CancelledError, ConnectionResetError):
        logger.info('SSE connection closed for session: %s', sessionid)
    finally:
        if msgqueue in avatar_session.msgqueues:
            avatar_session.msgqueues.remove(msgqueue)

    return response


async def admin_config(request):
    """Admin: Get global configuration parameters"""
    try:
        opt = request.app.get("opt")
        if opt:
            return json_ok(data={"config": vars(opt)})
        return json_error("Config not found")
    except Exception as e:
        logger.exception('admin_config exception:')
        return json_error(str(e))


async def admin_sessions(request):
    """Admin: Get active sessions and their configurations"""
    try:
        sessions_info = []
        for sid, avatar_session in session_manager.sessions.items():
            if avatar_session:
                s_opt = getattr(avatar_session, 'opt', None)
                s_data = {
                    "sessionid": sid,
                    "speaking": avatar_session.is_speaking() if hasattr(avatar_session, 'is_speaking') else False,
                    "recording": getattr(avatar_session, 'recording', False),
                }
                if s_opt:
                    s_data.update({
                        "model": getattr(s_opt, "model", ""),
                        "avatar_id": getattr(s_opt, "avatar_id", ""),
                        "REF_FILE": getattr(s_opt, "REF_FILE", ""),
                        "transport": getattr(s_opt, "transport", ""),
                        "batch_size": getattr(s_opt, "batch_size", 0),
                        "customopt": getattr(s_opt, "customopt", []),
                    })
                sessions_info.append(s_data)
        return json_ok(data={"sessions": sessions_info})
    except Exception as e:
        logger.exception('admin_sessions exception:')
        return json_error(str(e))


# ─── Route Registration ────────────────────────────────────────────────────

async def index(request):
    """Default homepage redirect"""
    opt = request.app.get("opt")
    pagename = 'index.html'
    if opt and opt.transport == 'rtmp':
        pagename = 'rtmpapi.html'
    elif opt and opt.transport == 'rtcpush':
        pagename = 'rtcpushapi.html'
    raise web.HTTPFound(f'/{pagename}')


async def track_start(request):
    """POST /api/track/start — Start automatic product sales playlist + priority comment queue."""
    try:
        params: dict = await request.json()
        sessionid = str(params.get("sessionid") or "").strip()
        if not sessionid:
            return json_error("sessionid is required")
        avatar_session = get_session(request, sessionid)
        if avatar_session is None:
            return json_error("session not found", code=404)

        opt = request.app.get("opt")
        track = playback_track_manager.start_track(
            sessionid=sessionid,
            avatar_session=avatar_session,
            opt=opt,
            product_codes=params.get("product_codes"),
            temperature=float(params.get("temperature", 0.4)),
            use_llm=bool(params.get("use_llm", True)),
            max_comments_per_cycle=int(params.get("max_comments_per_cycle", 2)),
            comment_ttl=float(params.get("comment_ttl", 60.0)),
            pause_between_items=float(params.get("pause_between_items", 0.8)),
        )
        return json_ok(data=track.get_status())
    except Exception as e:
        logger.exception("track_start exception:")
        return json_error(str(e))


async def track_stop(request):
    """POST /api/track/stop — Stop automatic PlaybackTrack loop for a session."""
    try:
        params: dict = await request.json()
        sessionid = str(params.get("sessionid") or "").strip()
        if not sessionid:
            return json_error("sessionid is required")
        interrupt = bool(params.get("interrupt", False))
        stopped = playback_track_manager.stop_track(sessionid, interrupt=interrupt)
        return json_ok(data={"sessionid": sessionid, "stopped": stopped})
    except Exception as e:
        logger.exception("track_stop exception:")
        return json_error(str(e))


async def track_comment(request):
    """POST /api/track/comment — Push a viewer comment into the Priority Queue (non-interrupting)."""
    try:
        params: dict = await request.json()
        sessionid = str(params.get("sessionid") or "").strip()
        text = str(params.get("text") or "").strip()
        username = str(params.get("username") or "").strip()
        raw_priority = params.get("priority", None)
        if not sessionid:
            return json_error("sessionid is required")
        if not text:
            return json_error("text is required")

        avatar_session = get_session(request, sessionid)
        if avatar_session is None:
            return json_error("session not found", code=404)

        opt = request.app.get("opt")
        track = playback_track_manager.get_or_create_comment_track(sessionid, avatar_session, opt)
        priority = int(raw_priority) if raw_priority is not None and str(raw_priority).strip() != "" else None
        loop = asyncio.get_event_loop()
        item, merged, merge_info = await loop.run_in_executor(
            None, track.enqueue_comment, text, username, priority
        )
        status = track.get_status()
        return json_ok(data={
            "item": item.to_dict(),
            "merged": merged,
            "merge_method": merge_info.get("method"),
            "similarity": merge_info.get("similarity"),
            "priority_label": PRIORITY_LABELS.get(item.priority, f"P{item.priority}"),
            "queue_size": status["queue_size"],
            "current_item": status["current_item"],
        })
    except ValueError as e:
        return json_error(str(e))
    except Exception as e:
        logger.exception("track_comment exception:")
        return json_error(str(e))


async def track_status(request):
    """GET /api/track/status?sessionid=<sid> — Return current playing item & priority queue."""
    try:
        sessionid = (request.query.get("sessionid") or "").strip()
        if not sessionid:
            return json_error("sessionid query parameter is required")
        track = playback_track_manager.get_track(sessionid)
        if track is None:
            return json_ok(data={
                "sessionid": sessionid,
                "running": False,
                "current_item": None,
                "queue": [],
                "queue_size": 0,
                "next_product_code": None,
                "playlist_codes": [],
                "stats": {},
                "history": [],
            })
        return json_ok(data=track.get_status())
    except Exception as e:
        logger.exception("track_status exception:")
        return json_error(str(e))


async def rtmp_start(request):
    """POST /api/rtmp/start — Create an on-demand RTMP streaming session using request config
    (falling back to config.yaml defaults for omitted fields)."""
    try:
        try:
            params: dict = await request.json()
            if not isinstance(params, dict):
                params = {}
        except Exception:
            params = {}

        opt = request.app.get("opt")
        client_sid = (str(params.pop("sessionid", "") or "").strip()) or None

        # Merge optional config overrides; force transport='rtmp'
        session_params = dict(params)
        session_params["transport"] = "rtmp"
        if not session_params.get("push_url"):
            default_push = (getattr(opt, "push_url", "") or "").strip() if opt else ""
            session_params["push_url"] = default_push or "rtmp://127.0.0.1:1935/live/livestream"

        try:
            sessionid = await session_manager.create_session(session_params, sessionid=client_sid)
        except MaxSessionError as e:
            return json_error(str(e), code=503)

        avatar_session = session_manager.get_session(sessionid)
        if avatar_session is None:
            return json_error("Failed to create RTMP session")

        quit_event = threading.Event()
        avatar_session.quit_event = quit_event
        render_thread = threading.Thread(
            target=avatar_session.render,
            args=(quit_event,),
            name=f"rtmp-render-{sessionid[:8]}",
            daemon=True,
        )
        avatar_session._rtmp_thread = render_thread
        render_thread.start()

        s_opt = getattr(avatar_session, "opt", None)
        actual_push_url = getattr(getattr(avatar_session, "output", None), "push_url", "") or getattr(s_opt, "push_url", "")
        logger.info("Started on-demand RTMP sessionid=%s -> %s", sessionid, actual_push_url)

        return json_ok(data={
            "sessionid": sessionid,
            "transport": "rtmp",
            "push_url": actual_push_url,
            "avatar_id": getattr(s_opt, "avatar_id", ""),
            "ref_file": getattr(s_opt, "REF_FILE", ""),
            "tts": getattr(s_opt, "tts", ""),
            "status": "running",
        })
    except Exception as e:
        logger.exception("rtmp_start exception:")
        return json_error(str(e))


async def rtmp_stop(request):
    """POST /api/rtmp/stop — Stop an active RTMP session and release resources."""
    try:
        params: dict = await request.json()
        sessionid = str(params.get("sessionid") or "").strip()
        if not sessionid:
            return json_error("sessionid is required")
        if not session_manager.has_session(sessionid):
            return json_error("session not found", code=404)

        session_manager.remove_session(sessionid)
        logger.info("Stopped RTMP sessionid=%s", sessionid)
        return json_ok(data={"sessionid": sessionid, "status": "stopped"})
    except Exception as e:
        logger.exception("rtmp_stop exception:")
        return json_error(str(e))


async def rtmp_status(request):
    """GET /api/rtmp/status — Inspect active RTMP session(s)."""
    try:
        sid_filter = (request.query.get("sessionid") or "").strip()
        items = []
        for sid, sess in list(session_manager.sessions.items()):
            if sess is None:
                continue
            if sid_filter and sid != sid_filter:
                continue
            s_opt = getattr(sess, "opt", None)
            if getattr(s_opt, "transport", "") != "rtmp":
                continue
            out = getattr(sess, "output", None)
            items.append({
                "sessionid": sid,
                "avatar_id": getattr(s_opt, "avatar_id", ""),
                "ref_file": getattr(s_opt, "REF_FILE", ""),
                "push_url": getattr(out, "push_url", getattr(s_opt, "push_url", "")),
                "speaking": sess.is_speaking() if hasattr(sess, "is_speaking") else False,
                "connected": getattr(out, "_container", None) is not None,
                "init_failed": bool(getattr(out, "_init_failed", False)),
            })
        return json_ok(data={"sessions": items})
    except Exception as e:
        logger.exception("rtmp_status exception:")
        return json_error(str(e))


async def get_ice_servers(request):
    """GET /api/ice-servers — Return STUN/TURN iceServers for browser RTCPeerConnection"""
    opt = request.app.get("opt")
    stun_url = getattr(opt, "stun", "") if opt else ""
    return json_ok(data={"iceServers": build_ice_servers_spec(stun_url)})


async def list_products(request):
    """GET /api/products — Return products from SQLite store (?active_only=false to include inactive)."""
    active_only = str(request.query.get("active_only", "true")).lower() not in ("0", "false", "no")
    return json_ok(data={"products": get_sample_products(active_only=active_only)})


async def get_product_detail(request):
    """GET /api/products/{code} — Return a single product by code."""
    code = (request.match_info.get("code") or "").strip()
    product = get_product_by_code(code)
    if product is None:
        return json_error(f"Product not found: {code}", code=404)
    return json_ok(data={"product": product})


async def create_products(request):
    """POST /api/products — Add one product (object) or multiple products (array or {'products': [...]})."""
    try:
        payload = await request.json()
        if isinstance(payload, list):
            saved = admin_db.bulk_upsert_products(payload, replace_all=False)
            return json_ok(data={"products": saved, "count": len(saved)})
        if isinstance(payload, dict) and isinstance(payload.get("products"), list):
            replace_all = bool(payload.get("replace_all", False))
            saved = admin_db.bulk_upsert_products(payload["products"], replace_all=replace_all)
            return json_ok(data={"products": saved, "count": len(saved), "replace_all": replace_all})
        if isinstance(payload, dict):
            saved_one = admin_db.upsert_product(payload)
            return json_ok(data={"product": saved_one})
        return json_error("Body must be a product JSON object, array, or {'products': [...]}")
    except ValueError as e:
        return json_error(str(e), code=400)
    except Exception as e:
        logger.exception("create_products exception:")
        return json_error(str(e))


async def update_product(request):
    """PUT /api/products/{code} — Update an existing product by code."""
    try:
        code = (request.match_info.get("code") or "").strip()
        if not code:
            return json_error("code is required", code=400)
        if admin_db.get_product(code) is None:
            return json_error(f"Product not found: {code}", code=404)
        payload = await request.json()
        if not isinstance(payload, dict):
            return json_error("JSON object required", code=400)
        payload["code"] = code
        saved = admin_db.upsert_product(payload)
        return json_ok(data={"product": saved})
    except ValueError as e:
        return json_error(str(e), code=400)
    except Exception as e:
        logger.exception("update_product exception:")
        return json_error(str(e))


async def delete_product(request):
    """DELETE /api/products/{code} — Remove a product from SQLite store."""
    try:
        code = (request.match_info.get("code") or "").strip()
        deleted = admin_db.delete_product(code)
        if deleted is None:
            return json_error(f"Product not found: {code}", code=404)
        return json_ok(data={"deleted": deleted})
    except Exception as e:
        logger.exception("delete_product exception:")
        return json_error(str(e))


async def speak_product(request):
    """POST /api/products/speak — Lightly paraphrase product script with LLM (temp 0.3-0.5)
    and optionally speak it immediately via echo (`put_msg_txt`) + EXPLAIN action."""
    try:
        params: dict = await request.json()
        product = params.get("product")
        if not isinstance(product, dict):
            code = str(params.get("product_code") or params.get("code") or "").strip()
            product = get_product_by_code(code)
            if product is None:
                return json_error(f"Product not found: {code}")

        use_llm = bool(params.get("use_llm", True))
        temperature = float(params.get("temperature", 0.4))
        speak = bool(params.get("speak", True))
        interrupt = bool(params.get("interrupt", True))
        trigger_action = bool(params.get("trigger_action", True))
        sessionid = str(params.get("sessionid") or "").strip()

        opt = request.app.get("opt")
        if use_llm:
            loop = asyncio.get_event_loop()
            gen = await loop.run_in_executor(None, paraphrase_product_script, product, opt, temperature)
            script = gen["script"]
            used_fallback = gen["used_fallback"]
            used_temp = gen["temperature"]
        else:
            script = str(product.get("base_script") or "").strip()
            used_fallback = False
            used_temp = temperature

        spoken = False
        if speak and sessionid:
            avatar_session = get_session(request, sessionid)
            if avatar_session is None:
                return json_error("session not found")
            if interrupt:
                avatar_session.flush_talk()
            if trigger_action and hasattr(avatar_session, "set_custom_state"):
                action_atype = int(params.get("action_audiotype") or product.get("action_audiotype") or 4)
                avatar_session.set_custom_state(action_atype, speak_voice_text=False)
            datainfo = {}
            if params.get("tts"):
                datainfo["tts"] = params.get("tts")
            # Speak via echo mode (direct TTS synthesis without second LLM call)
            avatar_session.put_msg_txt(script, datainfo)
            spoken = True

        return json_ok(data={
            "product": product,
            "script": script,
            "used_fallback": used_fallback,
            "temperature": used_temp,
            "spoken": spoken,
        })
    except Exception as e:
        logger.exception("speak_product exception:")
        return json_error(str(e))


def setup_routes(app):
    """Register all routes on aiohttp app"""
    app.router.add_get("/", index)
    app.router.add_post("/human", human)
    app.router.add_post("/humanaudio", humanaudio)
    app.router.add_post("/set_audiotype", set_audiotype)
    app.router.add_post("/record", record)
    app.router.add_post("/interrupt_talk", interrupt_talk)
    app.router.add_post("/is_speaking", is_speaking)
    app.router.add_get("/api/ice-servers", get_ice_servers)
    app.router.add_post("/api/rtmp/start", rtmp_start)
    app.router.add_post("/api/rtmp/stop", rtmp_stop)
    app.router.add_get("/api/rtmp/status", rtmp_status)
    app.router.add_post("/api/track/start", track_start)
    app.router.add_post("/api/track/stop", track_stop)
    app.router.add_post("/api/track/comment", track_comment)
    app.router.add_get("/api/track/status", track_status)
    app.router.add_get("/api/products", list_products)
    app.router.add_post("/api/products", create_products)
    app.router.add_post("/api/products/speak", speak_product)
    app.router.add_get("/api/products/{code}", get_product_detail)
    app.router.add_put("/api/products/{code}", update_product)
    app.router.add_delete("/api/products/{code}", delete_product)
    app.router.add_get("/api/admin/config", admin_config)
    app.router.add_get("/api/admin/sessions", admin_sessions)
    app.router.add_get('/sse', sse_handler)

    # ── Local ASR endpoint (SenseVoice/FunASR) ── Issue #604 ──
    try:
        from server.asr_server import asr_websocket_handler, is_funasr_available
        if is_funasr_available():
            app.router.add_get("/api/asr", asr_websocket_handler)
            logger.info("[ASR] Local SenseVoice ASR endpoint enabled at /api/asr")
        else:
            logger.info("[ASR] funasr not installed — local ASR endpoint disabled "
                        "(pip install funasr modelscope)")
    except Exception as e:
        logger.warning(f"[ASR] Failed to register ASR endpoint: {e}")

    # Register avatar generation / avatar management routes
    setup_avatar_routes(app)

    app.router.add_static('/', path='web')
