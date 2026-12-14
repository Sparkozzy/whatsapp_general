import os
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional
from fastapi import FastAPI, Depends, HTTPException, Header, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from arq import create_pool
from arq.connections import RedisSettings
import redis.asyncio as aioredis

from database import ClientDatabaseManager
from schemas import ZApiWebhookPayload, CrmWebhookPayload, NormalizedMessage, FupRequestPayload
from services.whatsapp import transcribe_audio

from services.agent import analyze_image, summarize_pdf_first_page
from worker import process_fup_request


# Global Redis and OpenAI clients
redis_client = None
arq_pool = None
openai_client = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    global redis_client, arq_pool, openai_client
    redis_url = os.getenv("REDIS_URL", "redis://localhost:6379")
    redis_client = aioredis.from_url(redis_url)
    arq_pool = await create_pool(RedisSettings.from_dsn(redis_url))
    
    openai_key = os.getenv("OPENAI_API_KEY") or os.getenv("Openai_api_key")
    if openai_key:
        from openai import AsyncOpenAI
        openai_client = AsyncOpenAI(api_key=openai_key)
        
    yield
    if redis_client:
        await redis_client.close()
    if arq_pool:
        await arq_pool.close()
    if openai_client:
        await openai_client.close()

app = FastAPI(title="MindFlow WhatsApp Multi-tenant API", lifespan=lifespan)

@app.get("/health")
@app.get("/health/live")
async def health_check():
    return {"status": "ok", "service": "whatsapp-general"}

@app.get("/health/ready")
async def health_ready():
    from fastapi.responses import JSONResponse
    try:
        if not redis_client:
            return JSONResponse(status_code=503, content={"status": "not_ready", "service": "whatsapp-general", "reason": "redis_uninitialized"})
        await asyncio.wait_for(redis_client.ping(), timeout=2.0)
        hb = await asyncio.wait_for(redis_client.get("worker:heartbeat:whatsapp_general"), timeout=2.0)
        if not hb:
            return JSONResponse(status_code=503, content={"status": "not_ready", "service": "whatsapp-general", "reason": "worker_heartbeat_missing"})
        return {"status": "ready", "service": "whatsapp-general", "worker_heartbeat": hb.decode() if isinstance(hb, bytes) else hb}
    except Exception as e:
        return JSONResponse(status_code=503, content={"status": "not_ready", "service": "whatsapp-general", "error": str(e)})


async def _notify_sentinel(request: Request, exc: Exception) -> None:
    try:
        import httpx
        sentinel_url = os.getenv("SENTINEL_URL", "https://sentinel-sentinel-api.bkpxmb.easypanel.host").rstrip("/")
        api_key = os.getenv("SENTINEL_API_KEY", os.getenv("WEBHOOK_API_KEY", ""))
        client_id = request.path_params.get("client_id") or request.query_params.get("client_id")
        payload = {
            "service": "whatsapp_general",
            "endpoint": str(request.url.path),
            "client_id": str(client_id) if client_id else None,
            "error_type": type(exc).__name__,
            "error_message": str(exc)[:500],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        headers = {"x-api-key": api_key} if api_key else {}
        async with httpx.AsyncClient(timeout=2.5) as client:
            await client.post(f"{sentinel_url}/api/v1/alerts", json=payload, headers=headers)
    except Exception:
        pass


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    await _notify_sentinel(request, exc)
    return JSONResponse(status_code=500, content={"detail": "Internal Server Error"})


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    body = await request.body()
    print("--- Request Validation Error ---")
    print(f"Errors: {exc.errors()}")
    print(f"Body: {body.decode('utf-8', errors='ignore')}")
    
    # Track the error in Supabase if client_id is available
    client_id = request.path_params.get("client_id")
    if client_id:
        try:
            import json
            try:
                body_json = json.loads(body)
            except Exception:
                body_json = {"raw_body": body.decode('utf-8', errors='ignore')}
            
            tenant_supabase = ClientDatabaseManager.get_client(client_id)
            tenant_supabase.table("workflow_executions").insert({
                "workflow_name": "whatsapp_flow",
                "status": "FAILED",
                "input_data": body_json,
                "error_details": f"Validation Error: {exc.errors()}",
                "completed_at": datetime.now(timezone.utc).isoformat()
            }).execute()
        except Exception as db_err:
            print(f"Failed to log validation error to Supabase: {db_err}")

    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={"detail": exc.errors(), "body": body.decode('utf-8', errors='ignore')}
    )

# Token security dependency
async def verify_mindflow_token(
    client_id: str,
    x_mindflow_token: Optional[str] = Header(None, alias="X-MindFlow-Token"),
    authorization: Optional[str] = Header(None),
    token: Optional[str] = Query(None)
):
    # Try to extract bearer token or query parameter if X-MindFlow-Token header is missing
    actual_token = x_mindflow_token
    if not actual_token and authorization and authorization.startswith("Bearer "):
        actual_token = authorization.split(" ")[1]
    if not actual_token and token:
        actual_token = token

    if not actual_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="MindFlow security token is missing."
        )

    try:
        config = ClientDatabaseManager.get_client_config(client_id)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e)
        )

    expected_token = config.get("mindflow_api_token")
    if not expected_token or actual_token != expected_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid security token."
        )

def sanitize_phone(phone: str) -> str:
    """
    Sanitizes phone number to E.164 format (+55DDXXXXXXXXX).
    """
    # Remove non-digits
    digits = "".join([c for c in phone if c.isdigit()])
    if not digits.startswith("55"):
        digits = "55" + digits
    return f"+{digits}"

async def handle_normalized_message(msg: NormalizedMessage):
    """
    Implements Redis Inbound Debounce and triggers background task.
    """
    global redis_client, arq_pool
    key = f"whatsapp_buffer:{msg.client_id}:{msg.phone}"
    
    # 0. Cancel any active/pending FUP jobs in Redis for this lead (lead interacted)
    try:
        clean_phone = "".join([c for c in msg.phone if c.isdigit()])
        fup_cancel_ids = [
            f"fup_check_{msg.client_id}_{clean_phone}",
            f"fup_action_{msg.client_id}_{clean_phone}",
            f"fup_cadence_{msg.client_id}_{clean_phone}_2",
            f"fup_cadence_{msg.client_id}_{clean_phone}_3"
        ]
        active_job = await redis_client.get(f"fup_active_job:{msg.client_id}:{clean_phone}")
        if active_job:
            fup_cancel_ids.append(active_job.decode() if isinstance(active_job, bytes) else str(active_job))
        for jid in set(fup_cancel_ids):
            await redis_client.zrem("arq:queue", jid)
            await redis_client.delete(f"arq:job:{jid}")
        await redis_client.delete(f"fup_active_job:{msg.client_id}:{clean_phone}")
    except Exception as cancel_err:
        print(f"[FUP Cancel Error] Failed to purge active FUP in Redis for {msg.phone}: {cancel_err}")

    # 1. Add message text to Redis list
    await redis_client.rpush(key, msg.text)
    await redis_client.expire(key, 3600)  # 1 hour TTL
    
    # 2. Get initial snapshot (Pre-Wait)
    pre_messages = await redis_client.lrange(key, 0, -1)
    
    # 3. Wait 20 seconds assynchronously (Debounce)
    await asyncio.sleep(20)
    
    # 4. Get final snapshot (Post-Wait)
    post_messages = await redis_client.lrange(key, 0, -1)
    
    # 5. Check if this is the winning execution thread
    if pre_messages == post_messages:
        # Clear buffer
        await redis_client.delete(key)
        
        # Aggregate messages
        aggregated_text = "\n".join([m.decode("utf-8") if isinstance(m, bytes) else m for m in post_messages])
        
        # Get tenant Supabase client
        tenant_supabase = ClientDatabaseManager.get_client(msg.client_id)
        
        # Create master record in workflow_executions
        # Storing the original incoming payload in input_data for error logging as requested
        res = tenant_supabase.table("workflow_executions").insert({
            "workflow_name": "whatsapp_flow",
            "status": "PENDING",
            "input_data": msg.raw_payload
        }).execute()
        
        execution_id = res.data[0]["id"]
        
        # Enqueue arq worker job
        await arq_pool.enqueue_job(
            "process_whatsapp_response",
            msg.client_id,
            msg.phone,
            aggregated_text,
            execution_id
        )



        return {
            "status": "accepted",
            "message": "Message buffered and execution scheduled.",
            "execution_id": execution_id
        }
    else:
        return {
            "status": "discarded",
            "message": "New messages arrived. Thread discarded."
        }

@app.post("/webhook/whatsapp/zapi/{client_id}")
async def zapi_webhook(
    client_id: str,
    payload: ZApiWebhookPayload,
    _ = Depends(verify_mindflow_token)
):
    if payload.eventType != "MESSAGE_RECEIVED":
        return {"status": "ignored", "reason": "Not a MESSAGE_RECEIVED event."}

    # Deduplication check: drop duplicate retries within 5 minutes
    if payload.messageId and redis_client:
        dedup_key = f"whatsapp_dedup:{client_id}:{payload.messageId}"
        is_new = await redis_client.set(dedup_key, "1", nx=True, ex=300)
        if not is_new:
            return {"status": "ignored", "reason": "duplicate_message_id"}

    content_type = payload.content.type.upper()
    phone = sanitize_phone(payload.content.details.sender_from)
    
    # Extract message or media details
    text = ""
    audio_url = None
    image_url = None

    if content_type == "TEXT":
        text = payload.content.text or ""
    elif content_type == "AUDIO":
        if payload.content.details.file:
            audio_url = payload.content.details.file.publicUrl or payload.content.details.file.url
            try:
                raw_transcription = await transcribe_audio(audio_url, openai_client)
                text = f"Audio: {raw_transcription}"
            except Exception as e:
                print(f"Failed to transcribe audio: {e}")
                text = "[Mensagem de Áudio]"
    elif content_type == "IMAGE":
        if payload.content.details.file:
            image_url = payload.content.details.file.publicUrl or payload.content.details.file.url
        caption = payload.content.text
        if image_url:
            try:
                text = await analyze_image(openai_client, image_url, caption=caption)
            except Exception as e:
                print(f"Failed to analyze image: {e}")
                text = f"[Imagem: {caption}]" if caption else "[Imagem enviada pelo usuário]"
        else:
            text = f"[Imagem: {caption}]" if caption else "[Imagem enviada pelo usuário]"
    elif content_type in ["DOCUMENT", "PDF", "FILE", "DOCUMENT_RECEIVED"]:
        file_url = None
        file_name = None
        if payload.content.details.file:
            file_url = payload.content.details.file.publicUrl or payload.content.details.file.url
            file_name = payload.content.details.file.fileName or payload.content.details.file.name
        caption = payload.content.text
        if file_url:
            try:
                text = await summarize_pdf_first_page(openai_client, file_url, file_name=file_name, caption=caption)
            except Exception as e:
                print(f"Failed to summarize PDF: {e}")
                parts = []
                if file_name:
                    parts.append(f"Arquivo: {file_name}")
                if caption and caption.strip():
                    parts.append(f"Legenda enviada com o arquivo: {caption.strip()}")
                text = f"[Documento PDF recebido | {' | '.join(parts)}]" if parts else "[Documento PDF recebido pelo usuário]"
        else:
            parts = []
            if file_name:
                parts.append(f"Arquivo: {file_name}")
            if caption and caption.strip():
                parts.append(f"Legenda enviada com o arquivo: {caption.strip()}")
            text = f"[Documento PDF recebido | {' | '.join(parts)}]" if parts else "[Documento PDF recebido pelo usuário]"

    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported media type: {content_type}"
        )

    msg = NormalizedMessage(
        client_id=client_id,
        phone=phone,
        text=text,
        type=content_type.lower(),
        message_id=payload.messageId,
        audio_url=audio_url,
        image_url=image_url,
        file_url=file_url if content_type in ["DOCUMENT", "PDF", "FILE", "DOCUMENT_RECEIVED"] else None,
        raw_payload=payload.model_dump()
    )
    
    res = await handle_normalized_message(msg)
    return res

@app.post("/webhook/whatsapp/crm/{client_id}")
async def crm_webhook(
    client_id: str,
    payload: CrmWebhookPayload,
    _ = Depends(verify_mindflow_token)
):
    content = payload.content
    if content.direction != "FROM_HUB" or not content.details:
        return {"status": "ignored", "reason": "Not an inbound message (direction is not FROM_HUB or missing details)."}

    content_type = content.type.upper()
    phone = sanitize_phone(content.details.sender_from)

    text = ""
    audio_url = None
    image_url = None
    file_url = None

    if content_type == "TEXT":
        text = content.text or ""
    elif content_type == "AUDIO":
        if content.details.file:
            audio_url = content.details.file.url or content.details.file.publicUrl
        try:
            raw_transcription = await transcribe_audio(audio_url, openai_client)
            text = f"Audio: {raw_transcription}"
        except Exception as e:
            print(f"Failed to transcribe audio: {e}")
            text = "[Mensagem de Áudio]"
    elif content_type == "IMAGE":
        if content.details.file:
            image_url = content.details.file.url or content.details.file.publicUrl
        caption = content.text
        if image_url:
            try:
                text = await analyze_image(openai_client, image_url, caption=caption)
            except Exception as e:
                print(f"Failed to analyze image: {e}")
                text = f"[Imagem: {caption}]" if caption else "[Imagem enviada pelo usuário]"
        else:
            text = f"[Imagem: {caption}]" if caption else "[Imagem enviada pelo usuário]"
    elif content_type in ["DOCUMENT", "PDF", "FILE", "DOCUMENT_RECEIVED"]:
        file_name = None
        if content.details.file:
            file_url = content.details.file.url or content.details.file.publicUrl
            file_name = content.details.file.fileName or content.details.file.name
        caption = content.text
        if file_url:
            try:
                text = await summarize_pdf_first_page(openai_client, file_url, file_name=file_name, caption=caption)
            except Exception as e:
                print(f"Failed to summarize PDF: {e}")
                parts = []
                if file_name:
                    parts.append(f"Arquivo: {file_name}")
                if caption and caption.strip():
                    parts.append(f"Legenda enviada com o arquivo: {caption.strip()}")
                text = f"[Documento PDF recebido | {' | '.join(parts)}]" if parts else "[Documento PDF recebido pelo usuário]"
        else:
            parts = []
            if file_name:
                parts.append(f"Arquivo: {file_name}")
            if caption and caption.strip():
                parts.append(f"Legenda enviada com o arquivo: {caption.strip()}")
            text = f"[Documento PDF recebido | {' | '.join(parts)}]" if parts else "[Documento PDF recebido pelo usuário]"

    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported media type: {content_type}"
        )

    msg = NormalizedMessage(
        client_id=client_id,
        phone=phone,
        text=text,
        type=content_type.lower(),
        audio_url=audio_url,
        image_url=image_url,
        file_url=file_url,
        raw_payload=payload.model_dump()
    )

    res = await handle_normalized_message(msg)
    return res


@app.post("/webhook/whatsapp/fup/{client_id}")
async def fup_webhook(
    client_id: str,
    payload: FupRequestPayload,
    _ = Depends(verify_mindflow_token)
):
    """
    Endpoint para recepção e orquestração de follow-up (FUP) sob demanda.
    Processa a decisão e agendamento de forma autônoma e assíncrona,
    sem exigir alteração ou redeploy no worker legado.
    """
    global arq_pool, openai_client
    phone = sanitize_phone(payload.phone)
    tenant_supabase = ClientDatabaseManager.get_client(client_id)

    # 1. Registro mestre inicial EDW (PENDING)
    res = tenant_supabase.table("workflow_executions").insert({
        "workflow_name": "fup_flow",
        "status": "PENDING",
        "input_data": payload.model_dump()
    }).execute()

    execution_id = res.data[0]["id"]

    # 2. Executa o workflow de FUP de forma assíncrona in-process (background)
    ctx = {
        "openai": openai_client,
        "redis": arq_pool
    }

    asyncio.create_task(
        process_fup_request(
            ctx=ctx,
            client_id=client_id,
            phone=phone,
            execution_id=execution_id,
            custom_context=payload.custom_context
        )
    )

    return {
        "status": "accepted",
        "message": "FUP request initiated successfully in background.",
        "execution_id": execution_id
    }




