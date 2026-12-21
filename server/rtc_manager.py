###############################################################################
#  WebRTC Connection Management + RTC Audio/Video Reception
###############################################################################

import os
import json
import asyncio
import random
import copy
from typing import Dict, Optional
import queue

from dotenv import load_dotenv
from aiohttp import web
from aiortc import RTCPeerConnection, RTCSessionDescription, RTCIceServer, RTCConfiguration
from aiortc.rtcrtpsender import RTCRtpSender

from utils.logger import logger

load_dotenv()


# def _rand_session_id(n: int = 6) -> int:
#     """Generate a random N-digit session ID"""
#     return random.randint(10 ** (n - 1), 10 ** n - 1)


from server.session_manager import session_manager
from server.session_manager import MaxSessionError

def build_ice_servers_spec(stun_url: str = "") -> list[dict]:
    """Build WebRTC iceServers list (JSON-serializable) from STUN + optional TURN env vars.

    Supported env vars:
      - TURN_URLS: comma-separated STUN/TURN URLs (e.g. 'turn:global.relay.metered.ca:80,turn:global.relay.metered.ca:443?transport=tcp')
      - TURN_USERNAME / TURN_CREDENTIAL: credentials for TURN servers
      - ICE_SERVERS_JSON: optional full JSON array overriding TURN_* (e.g. copied directly from Metered.ca)
    """
    servers: list[dict] = []
    if stun_url:
        servers.append({"urls": [stun_url]})
    if "stun:stun.l.google.com:19302" not in (stun_url or ""):
        servers.append({"urls": ["stun:stun.l.google.com:19302"]})

    raw_json = (os.getenv("ICE_SERVERS_JSON") or "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict) and item.get("urls"):
                        servers.append(item)
                return servers
        except Exception as e:
            logger.warning(f"Invalid ICE_SERVERS_JSON ignored: {e}")

    turn_urls_raw = (os.getenv("TURN_URLS") or os.getenv("TURN_URL") or "").strip()
    if turn_urls_raw:
        urls = [u.strip() for u in turn_urls_raw.split(",") if u.strip()]
        username = (os.getenv("TURN_USERNAME") or "").strip()
        credential = (os.getenv("TURN_CREDENTIAL") or "").strip()
        if urls:
            entry: dict = {"urls": urls}
            if username:
                entry["username"] = username
            if credential:
                entry["credential"] = credential
            servers.append(entry)

    return servers


def build_aiortc_ice_servers(stun_url: str = "") -> list[RTCIceServer]:
    """Convert iceServers spec into aiortc RTCIceServer objects."""
    result: list[RTCIceServer] = []
    for item in build_ice_servers_spec(stun_url):
        urls = item.get("urls")
        if not urls:
            continue
        result.append(RTCIceServer(
            urls=urls,
            username=item.get("username"),
            credential=item.get("credential"),
        ))
    return result


class RTCManager:
    """
    WebRTC Connection Manager.
    
    Manages PeerConnection lifecycle, audio/video tracks, and DataChannel.
    """

    def __init__(self, opt):
        """
        Args:
            opt: Global configuration
        """
        self.opt = opt
        self.pcs: set = set()

    async def _create_pc_and_answer(self, avatar_session, sessionid, offer):
        """Create PeerConnection, add tracks, exchange SDP, and return answered pc"""
        ice_servers = build_aiortc_ice_servers(getattr(self.opt, "stun", ""))
        pc = RTCPeerConnection(
            configuration=RTCConfiguration(iceServers=ice_servers)
        )
        self.pcs.add(pc)

        @pc.on("connectionstatechange")
        async def on_connectionstatechange():
            logger.info("Connection state is %s", pc.connectionState)
            if pc.connectionState in ("failed", "closed"):
                await pc.close()
                self.pcs.discard(pc)
                session_manager.remove_session(sessionid)

        # Add outbound tracks
        from server.webrtc import HumanPlayer
        player = HumanPlayer(avatar_session)
        pc.addTrack(player.audio)
        pc.addTrack(player.video)

        # Set codec preferences
        capabilities = RTCRtpSender.getCapabilities("video")
        preferences = list(filter(lambda x: x.name == "H264", capabilities.codecs))
        preferences += list(filter(lambda x: x.name == "VP8", capabilities.codecs))
        preferences += list(filter(lambda x: x.name == "rtx", capabilities.codecs))
        transceiver = pc.getTransceivers()[1]
        transceiver.setCodecPreferences(preferences)

        # DataChannel (pushes subtitles and other messages)
        self._setup_datachannel(pc, avatar_session)

        await pc.setRemoteDescription(offer)
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)

        return pc

    async def handle_offer(self, request):
        """Handle WebRTC offer signaling"""
        params = await request.json()
        offer = RTCSessionDescription(sdp=params["sdp"], type=params["type"])

        try:
            sessionid = await session_manager.create_session(params)
        except MaxSessionError as e:
            logger.warning("Rejecting offer: %s", e)
            return web.Response(
                content_type="application/json",
                text=json.dumps({"code": -1, "msg": str(e)}),
            )
        logger.info('offer sessionid=%s', sessionid)

        pc = await self._create_pc_and_answer(
            session_manager.get_session(sessionid), sessionid, offer
        )

        return web.Response(
            content_type="application/json",
            text=json.dumps({
                "sdp": pc.localDescription.sdp,
                "type": pc.localDescription.type,
                "sessionid": sessionid,
            }),
        )

    def _setup_datachannel(self, pc, avatar_session):
        """Configure DataChannel: push messages from avatar_session queue to client"""
        async def send_msg(channel, msgqueue):
            try:
                while True:
                    try:
                        msg = msgqueue.get_nowait()
                        channel.send(msg)
                    except queue.Empty:
                        await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                logger.info('send_msg was cancelled')
            finally:
                logger.info('datachannel close')

        @pc.on("datachannel")
        async def on_datachannel(channel):
            logger.info("datachannel open: %s", channel.label)
            msgqueue = queue.Queue()
            avatar_session.add_msgqueue(msgqueue)
            task = asyncio.ensure_future(send_msg(channel, msgqueue))

            @channel.on("close")
            async def on_close():
                task.cancel()
                if msgqueue in avatar_session.msgqueues:
                    avatar_session.msgqueues.remove(msgqueue)

            @channel.on("message")
            async def on_message(message):
                if isinstance(message, str) and message.startswith("ping"):
                    channel.send("pong" + message[4:])

    async def handle_whep(self, request):
        """
        Handle WHEP signaling (WebRTC HTTP Egress Protocol)

        - Request body is raw SDP offer (Content-Type: application/sdp)
        - Extra parameters are passed via query string (avatar, tts, tts_server, etc.)
        - Returns SDP answer (Content-Type: application/sdp)
        - sessionid is returned via X-Session-ID response header
        """
        params = dict(request.query)
        # Client may specify a custom sessionid via query param; auto-generated if omitted
        client_sid = params.pop("sessionid", None)

        offer_sdp = await request.text()
        offer = RTCSessionDescription(sdp=offer_sdp, type="offer")

        try:
            sessionid = await session_manager.create_session(params, sessionid=client_sid)
        except MaxSessionError as e:
            logger.warning("Rejecting whep: %s", e)
            return web.Response(
                status=503,
                content_type="text/plain",
                text=str(e),
            )
        logger.info("whep sessionid=%s", sessionid)

        pc = await self._create_pc_and_answer(
            session_manager.get_session(sessionid), sessionid, offer
        )

        return web.Response(
            status=201,
            content_type="application/sdp",
            text=pc.localDescription.sdp,
            headers={"X-Session-ID": sessionid},
        )

    async def handle_rtcpush(self, push_url, sessionid: str):
        """RTCPush mode: actively push stream"""
        import aiohttp
        await session_manager.create_session({}, sessionid)
        avatar_session = session_manager.get_session(sessionid)

        pc = RTCPeerConnection()
        self.pcs.add(pc)

        @pc.on("connectionstatechange")
        async def on_connectionstatechange():
            logger.info("Connection state is %s", pc.connectionState)
            if pc.connectionState == "failed":
                await pc.close()
                self.pcs.discard(pc)

        from server.webrtc import HumanPlayer
        player = HumanPlayer(avatar_session)
        pc.addTrack(player.audio)
        pc.addTrack(player.video)

        await pc.setLocalDescription(await pc.createOffer())

        async with aiohttp.ClientSession() as session:
            async with session.post(push_url, data=pc.localDescription.sdp) as response:
                answer_sdp = await response.text()

        await pc.setRemoteDescription(
            RTCSessionDescription(sdp=answer_sdp, type='answer')
        )

    async def shutdown(self):
        """Close all PeerConnections"""
        coros = [pc.close() for pc in self.pcs]
        await asyncio.gather(*coros)
        self.pcs.clear()
