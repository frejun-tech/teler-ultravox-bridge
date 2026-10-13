import base64
import json
import logging

from fastapi import APIRouter, HTTPException, WebSocket, status
from fastapi.responses import JSONResponse
from fastapi.websockets import WebSocketState
from pydantic import BaseModel

from app.core.config import settings
from app.utils.get_join_url import get_join_url
from teler import AsyncClient, CallFlow
from teler.streams import StreamConnector, StreamOp, StreamType

logger = logging.getLogger(__name__)
router = APIRouter()


class CallFlowRequest(BaseModel):
    call_id: str
    account_id: str
    from_number: str
    to_number: str


class CallRequest(BaseModel):
    from_number: str
    to_number: str


async def call_stream_handler(message: str):
    """
    Teler -> Ultravox: forward 8 kHz PCM Linear16 audio as raw bytes.
    """
    try:
        data = json.loads(message)
        if data.get("type") != "audio":
            return ({}, StreamOp.PASS)
        audio_bytes = base64.b64decode(data["data"]["audio_b64"])
        return (audio_bytes, StreamOp.RELAY)
    except Exception as e:
        logger.error(f"Error in call stream handler: {e}")
        return ({}, StreamOp.PASS)


def remote_stream_handler():
    """
    Ultravox -> Teler: buffer raw audio and relay it as base64 chunks.
    """
    audio_buffer = bytearray()
    chunk_id = 0

    async def handler(message):
        nonlocal chunk_id
        try:
            if isinstance(message, (bytes, bytearray)):
                audio_buffer.extend(message)
                if len(audio_buffer) < settings.CHUNK_BUFFER_SIZE:
                    return ({}, StreamOp.PASS)
                payload = json.dumps(
                    {
                        "type": "audio",
                        "audio_b64": base64.b64encode(bytes(audio_buffer)).decode("utf-8"),
                        "chunk_id": chunk_id,
                    }
                )
                audio_buffer.clear()
                chunk_id += 1
                return (payload, StreamOp.RELAY)

            data = json.loads(message)
            msg_type = data.get("type")
            if msg_type == "playback_clear_buffer":
                audio_buffer.clear()
                return (json.dumps({"type": "clear"}), StreamOp.RELAY)
            elif msg_type == "call_started":
                logger.info(f"Call started, call_id: {data.get('callId')}")
            elif msg_type == "transcript":
                logger.debug(f"{str(data.get('role')).capitalize()} Conversation: {data.get('text')}")
            elif msg_type == "state":
                logger.info(f"State of the agent is: {data.get('state')}")
            else:
                logger.debug(f"Message: {data}")
            return ({}, StreamOp.PASS)
        except Exception as e:
            logger.error(f"[ultravox] Error processing message: {type(e).__name__}: {e}")
            return ({}, StreamOp.PASS)

    return handler


@router.get("/")
async def root():
    return {"message": "Welcome to the Teler-ultravox bridge"}


@router.post("/flow", status_code=status.HTTP_200_OK, include_in_schema=False)
async def stream_flow(payload: CallFlowRequest):
    """
    Return stream flow as JSON Response containing websocket url to connect
    """
    ws_url = f"wss://{settings.SERVER_DOMAIN}/api/v1/calls/media-stream"
    return JSONResponse(
        CallFlow.stream(
            ws_url=ws_url,
            sample_rate="8k",
            chunk_size=1200,
            record=True,
        )
    )


@router.post("/initiate-call", status_code=status.HTTP_200_OK)
async def initiate_call(call_request: CallRequest):
    """
    Initiate a call using Teler SDK.
    """
    try:
        if not settings.ULTRAVOX_API_KEY:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="ultravox_API_KEY not configured"
            )
        async with AsyncClient(api_key=settings.TELER_API_KEY, timeout=10) as client:
            call = await client.voice.calls.create(
                from_number=call_request.from_number,
                to_number=call_request.to_number,
                flow_url=f"https://{settings.SERVER_DOMAIN}/api/v1/calls/flow",
                status_callback_url=f"https://{settings.SERVER_DOMAIN}/api/v1/webhooks/receiver",
                record=True,
            )
        logger.info(f"Call created: {call}")
        return JSONResponse(content={"success": True, "call_id": call.id})
    except Exception as e:
        logger.error(f"Failed to create call: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Call creation failed."
        )


@router.websocket("/media-stream")
async def media_stream(websocket: WebSocket):
    """
    Handle received and sent audio chunks, Teler -> Ultravox, Ultravox -> Teler
    """
    await websocket.accept()
    logger.info("Bridge Web Socket Connected")

    try:
        if not settings.ULTRAVOX_API_KEY:
            await websocket.close(code=1008, reason="ULTRAVOX API KEY not configured")
            return

        ultravox_join_url = await get_join_url()
        if not ultravox_join_url:
            await websocket.close(code=1008, reason="Ultravox Join URL not configured")
            return

        connector = StreamConnector(
            stream_type=StreamType.BIDIRECTIONAL,
            remote_url=ultravox_join_url,
            call_stream_handler=call_stream_handler,
            remote_stream_handler=remote_stream_handler(),
        )
        await connector.bridge_stream(websocket)
    except Exception as e:
        logger.error(f"Error in media stream: {type(e).__name__}: {e}")
        if websocket.client_state != WebSocketState.DISCONNECTED:
            await websocket.close()
