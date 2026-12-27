import os
import asyncio
from datetime import datetime, timezone, timedelta
from typing import Callable, Any, Dict, Optional
from openai import AsyncOpenAI

from arq import cron
from arq.connections import RedisSettings

from database import ClientDatabaseManager, master_supabase
from services.whatsapp import send_text, send_audio
from services.agent import (
    generate_llm_response,
    generate_llm_response_with_mcp,
    split_whatsapp_messages,
    generate_tts_audio,
    generate_fup_decision
)
import httpx


def _clean_null_bytes(val: Any) -> Any:
    if isinstance(val, str):
        return val.replace("\x00", "")
    elif isinstance(val, dict):
        return {k: _clean_null_bytes(v) for k, v in val.items()}
    elif isinstance(val, list):
        return [_clean_null_bytes(item) for item in val]
    return val

def _filter_chat_history_window(raw_rows: list, max_turns: int = 10, max_fup: int = 2) -> list:
    """
    Converts raw n8n_chat_histories rows (chronological order) into OpenAI messages,
    keeping at most max_fup '[Follow-up ...]' messages so automated follow-ups never
    crowd out real lead messages from the last max_turns window.
    """
    history = []
    fup_seen = 0
    for row in reversed(raw_rows):
        msg = row.get("message") or {}
        msg_type = msg.get("type")
        content = msg.get("content", "")
        if isinstance(content, dict):
            content = content.get("output") or content.get("text") or str(content)
        elif not isinstance(content, str):
            content = str(content)

        is_fup = msg_type != "human" and content.lstrip().startswith("[Follow-up ")
        if is_fup:
            if fup_seen >= max_fup:
                continue
            fup_seen += 1

        role = "user" if msg_type == "human" else "assistant"
        history.append({"role": role, "content": content})
        if len(history) >= max_turns:
            break

    return list(reversed(history))


def _flush_step_buffer(tenant_supabase: Any, step_buffer: list) -> None:
    if not step_buffer:
        return
    try:
        tenant_supabase.table("workflow_step_executions").insert(step_buffer).execute()
    except Exception as flush_err:
        print(f"[Step Buffer Warning] Falha ao gravar batch de steps no Supabase: {flush_err}")
    finally:
        step_buffer.clear()


# EDW Step execution helper with retry and tracking
async def run_step_with_retry(
    step_name: str,
    execution_id: str,
    tenant_supabase: Any,
    worker_func: Callable[[], Any],
    input_data: Dict[str, Any] = None,
    max_retries: int = 3,
    step_buffer: Optional[list] = None
) -> Any:
    """
    Runs a workflow step, registers executions in workflow_step_executions
    (or appends to step_buffer for single batch insert), and executes retry
    logic with exponential backoff + jitter.
    """
    attempt = 1
    delay = 1.0
    safe_input = _clean_null_bytes(input_data)
    
    while attempt <= max_retries:
        started_at = datetime.now(timezone.utc).isoformat()
        step_id = None

        if step_buffer is None:
            # Create running step execution record immediately (legacy mode)
            step_exec = tenant_supabase.table("workflow_step_executions").insert({
                "execution_id": execution_id,
                "step_name": step_name,
                "status": "RUNNING",
                "attempt": attempt,
                "input_data": safe_input,
                "started_at": started_at
            }).execute()
            step_id = step_exec.data[0]["id"]
        
        try:
            # Execute logic
            result = await worker_func()
            safe_output = _clean_null_bytes(result if isinstance(result, dict) else {"result": str(result)})
            completed_at = datetime.now(timezone.utc).isoformat()
            
            if step_buffer is not None:
                step_buffer.append({
                    "execution_id": execution_id,
                    "step_name": step_name,
                    "status": "SUCCESS",
                    "attempt": attempt,
                    "input_data": safe_input,
                    "output_data": safe_output,
                    "started_at": started_at,
                    "completed_at": completed_at
                })
            else:
                tenant_supabase.table("workflow_step_executions").update({
                    "status": "SUCCESS",
                    "output_data": safe_output,
                    "completed_at": completed_at
                }).eq("id", step_id).execute()
            
            return result
            
        except Exception as e:
            error_msg = _clean_null_bytes(str(e))
            completed_at = datetime.now(timezone.utc).isoformat()
            
            if step_buffer is not None:
                step_buffer.append({
                    "execution_id": execution_id,
                    "step_name": step_name,
                    "status": "FAILED",
                    "attempt": attempt,
                    "input_data": safe_input,
                    "error_details": error_msg,
                    "started_at": started_at,
                    "completed_at": completed_at
                })
            else:
                tenant_supabase.table("workflow_step_executions").update({
                    "status": "FAILED",
                    "error_details": error_msg,
                    "completed_at": completed_at
                }).eq("id", step_id).execute()
            
            if attempt == max_retries:
                raise e

            # Exponential backoff + jitter
            import sys
            await asyncio.sleep(delay + (sys.float_info.min or 0.1))
            delay *= 2
            attempt += 1

# ARQ Worker Task
async def process_whatsapp_response(ctx: Dict[str, Any], client_id: str, phone: str, aggregated_text: str, execution_id: str):
    tenant_supabase = ClientDatabaseManager.get_client(client_id)
    openai_client = ctx["openai"]
    
    # Update master workflow status to RUNNING
    tenant_supabase.table("workflow_executions").update({
        "status": "RUNNING",
        "started_at": datetime.now(timezone.utc).isoformat()
    }).eq("id", execution_id).execute()
    
    try:
        # Fetch configurations
        config = ClientDatabaseManager.get_client_config(client_id)
        prompt_id = config.get("prompt_id")
        voice_id = config.get("voice_id") or "nova"
        
        # TTS Provider configs (Supabase)
        tts_provider = config.get("tts_provider") or "openai"
        tts_format = config.get("tts_format") or "mp3"
        tts_latency = config.get("tts_latency") or "normal"
        
        # Fetch LLM configurations (defaulting to gpt-4o instead of legacy gpt-4)
        llm_model = config.get("llm_model") or "gpt-4o"
        llm_temp = config.get("llm_temperature")
        llm_temperature = float(llm_temp) if llm_temp is not None else 0.8
        
        fallback_llm_model = config.get("fallback_llm_model") or "gpt-4o-mini"
        fallback_llm_temp = config.get("fallback_llm_temperature")
        fallback_llm_temperature = float(fallback_llm_temp) if fallback_llm_temp is not None else 0.7
        
        # 1. Blacklist check
        async def blacklist_check():
            res = tenant_supabase.table("Blacklist_Mindflow").select("id").eq("Número", phone).execute()
            if res.data:
                raise ValueError("USER_BLACKLISTED")
            return {"status": "clean"}
            
        try:
            await run_step_with_retry("whatsapp_flow_blacklist_check", execution_id, tenant_supabase, blacklist_check, {"phone": phone})
        except ValueError as e:
            if str(e) == "USER_BLACKLISTED":
                # Finish master as SUCCESS (business outcome: ignored blacklisted)
                tenant_supabase.table("workflow_executions").update({
                    "status": "SUCCESS",
                    "output_data": {"outcome": "ignored_blacklisted"},
                    "completed_at": datetime.now(timezone.utc).isoformat()
                }).eq("id", execution_id).execute()
                return

        # 2. Check and Create Lead
        async def lead_check_and_create():
            res = tenant_supabase.table("Leads_Mindflow").select("*").eq("Número", phone).execute()
            lead_data = res.data[0] if res.data else None
            
            if not lead_data:
                # Create lead
                res_create = tenant_supabase.table("Leads_Mindflow").insert({
                    "Número": phone,
                    "created_at": datetime.now(timezone.utc).isoformat()
                }).execute()
                lead_data = res_create.data[0]
                created = True
            else:
                created = False
            return {"lead": lead_data, "created": created}
            
        lead_res = await run_step_with_retry("whatsapp_flow_lead_check_create", execution_id, tenant_supabase, lead_check_and_create, {"phone": phone})
        lead = lead_res["lead"]

        # 3. Update Last Message Time
        async def update_last_msg():
            tenant_supabase.table("Leads_Mindflow").update({
                "data ultima msgm": datetime.now(timezone.utc).isoformat(),
                "Ultima msgm (texto)": aggregated_text
            }).eq("Número", phone).execute()
            return {"status": "updated"}
            
        await run_step_with_retry("whatsapp_flow_update_last_msg_time", execution_id, tenant_supabase, update_last_msg, {"phone": phone, "message": aggregated_text})

        # 4. Fetch Prompt (with short TTL cache)
        async def fetch_prompt():
            if not prompt_id:
                raise ValueError("prompt_id not configured for this client.")
            raw_prompt = ClientDatabaseManager.get_prompt_text(prompt_id)
            
            from zoneinfo import ZoneInfo
            now_br = datetime.now(ZoneInfo("America/Sao_Paulo")).strftime("%d/%m/%Y %H:%M:%S")
            
            mutaveis_section = (
                f"\n\n<informações_mutáveis>\n"
                f"Horario atual (brasilia): {now_br}\n"
                f"Número de celular: {phone}\n"
                f"</informações_mutáveis>"
            )
            
            lead_name = (lead.get("Nome") if isinstance(lead, dict) else None) or "Cliente"
            lead_email = (lead.get("Email") if isinstance(lead, dict) else None) or "."
            
            formatted_prompt = (
                str(raw_prompt)
                .replace("{{$now}}", now_br)
                .replace("{{now}}", now_br)
                .replace("{{number}}", phone)
                .replace("{{phone}}", phone)
                .replace("{{sender_phone}}", phone)
                .replace("{{numero_do_lead}}", phone)
                .replace("{{client_id}}", str(client_id))
                .replace("{{lead_name}}", lead_name)
                .replace("{{customer_name}}", lead_name)
                .replace("{{email}}", lead_email)
            ) + mutaveis_section
            
            return {"prompt": formatted_prompt}
            
        prompt_res = await run_step_with_retry("whatsapp_flow_fetch_prompt", execution_id, tenant_supabase, fetch_prompt, {"prompt_id": prompt_id})
        system_prompt = prompt_res["prompt"]

        # 5. Load Chat History (fetch 15, keep max 2 FUP entries so real lead turns stay intact)
        async def load_chat_history():
            # Query n8n_chat_histories table inside client's DB
            try:
                res = tenant_supabase.table("n8n_chat_histories")\
                    .select("message, id")\
                    .eq("session_id", phone)\
                    .order("id", desc=True)\
                    .limit(15)\
                    .execute()
                # Reverse to get chronological order
                raw_history = list(reversed(res.data))
                history = _filter_chat_history_window(raw_history, max_turns=10, max_fup=2)
            except Exception:
                # If table does not exist or fails, return empty list
                history = []
            return {"history": history}
            
        history_res = await run_step_with_retry("whatsapp_flow_load_history", execution_id, tenant_supabase, load_chat_history, {"phone": phone})
        chat_history = history_res["history"]

        # 6. Generate Agent Response (LLM)
        async def call_agent_llm():
            client_mcp_urls = config.get("mcp_urls")
            if not client_mcp_urls or not isinstance(client_mcp_urls, list):
                env_mcp = os.getenv("SCHEDULE_MCP_URL")
                client_mcp_urls = [env_mcp] if env_mcp else ["https://schedule-github.bkpxmb.easypanel.host/mcp"]

            mcp_api_key = os.getenv("SCHEDULE_MCP_API_KEY") or "mf_sk_2026_pre_call_xK9v3Qm7bR4wT1nZ"

            if client_mcp_urls:
                res = await generate_llm_response_with_mcp(
                    openai_client,
                    system_prompt,
                    chat_history,
                    aggregated_text,
                    mcp_urls=client_mcp_urls,
                    mcp_api_key=mcp_api_key,
                    model=llm_model,
                    temperature=llm_temperature,
                    execution_id=execution_id,
                    tenant_supabase=tenant_supabase,
                    session_id=phone,
                    user_id=client_id,
                    tags=["whatsapp_flow", f"client:{client_id}"]
                )
            else:
                res = await generate_llm_response(
                    openai_client,
                    system_prompt,
                    chat_history,
                    aggregated_text,
                    model=llm_model,
                    temperature=llm_temperature,
                    fallback_model=fallback_llm_model,
                    fallback_temperature=fallback_llm_temperature,
                    session_id=phone,
                    user_id=client_id,
                    tags=["whatsapp_flow", f"client:{client_id}"]
                )
            return res
            
        response_data = await run_step_with_retry(
            "whatsapp_flow_llm_response",
            execution_id,
            tenant_supabase,
            call_agent_llm,
            {"message": aggregated_text},
            max_retries=1
        )
        response_type = response_data.get("type", "texto")
        output_text = response_data.get("output", "")
        direct_messages = response_data.get("messages")

        # 7. Dispatch Response (Text / Audio)
        if response_type == "audio":
            # Generate Audio
            async def generate_audio():
                if tts_provider == "fish":
                    from services.agent import generate_fish_audio
                    try:
                        audio_b64 = await generate_fish_audio(
                            text=output_text, 
                            model_id=voice_id,
                            audio_format=tts_format,
                            latency=tts_latency
                        )
                    except Exception as e:
                        print(f"Fallback para OpenAI TTS devido a erro na Fish Audio: {e}")
                        audio_b64 = await generate_tts_audio(openai_client, output_text, voice="nova")
                else:
                    try:
                        audio_b64 = await generate_tts_audio(openai_client, output_text, voice=voice_id)
                    except Exception as e:
                        print(f"Erro na OpenAI com a voz '{voice_id}': {e}. Usando 'nova' como fallback de segurança.")
                        audio_b64 = await generate_tts_audio(openai_client, output_text, voice="nova")
                    
                return {"audio_b64_len": len(audio_b64), "audio_b64": audio_b64}
                
            audio_res = await run_step_with_retry("whatsapp_flow_tts_generation", execution_id, tenant_supabase, generate_audio, {"text": output_text})
            audio_b64 = audio_res["audio_b64"]
            
            # Send Audio
            async def send_audio_zapi():
                res = await send_audio(config, phone, audio_b64)
                return res
                
            await run_step_with_retry("whatsapp_flow_send_audio", execution_id, tenant_supabase, send_audio_zapi, {"phone": phone})
        else:
            # Use bubbles already structured by the main LLM (zero extra LLM call)
            # with deterministic Python safety splitter as fallback
            if isinstance(direct_messages, list) and direct_messages:
                messages_to_send = [m.strip() for m in direct_messages if m and m.strip()]
            else:
                messages_to_send = split_whatsapp_messages(output_text, max_chars=320)

            if not output_text and messages_to_send:
                output_text = "\n\n".join(messages_to_send)

            # Send each text message with 1.5s delay
            async def send_text_messages():
                sent_results = []
                for i, msg in enumerate(messages_to_send):
                    if i > 0:
                        await asyncio.sleep(1.5)
                    res = await send_text(config, phone, msg)
                    sent_results.append(res)
                return {"sent": sent_results}
                
            await run_step_with_retry("whatsapp_flow_send_messages", execution_id, tenant_supabase, send_text_messages, {"phone": phone, "messages": messages_to_send})

        # 8. Save Memory
        async def save_chat_memory():
            try:
                # Add user message
                tenant_supabase.table("n8n_chat_histories").insert({
                    "session_id": phone,
                    "message": {
                        "type": "human",
                        "content": aggregated_text,
                        "additional_kwargs": {},
                        "response_metadata": {}
                    },
                    "created_at": datetime.now(timezone.utc).isoformat()
                }).execute()
                # Add assistant response
                tenant_supabase.table("n8n_chat_histories").insert({
                    "session_id": phone,
                    "message": {
                        "type": "ai",
                        "content": output_text,
                        "additional_kwargs": {},
                        "response_metadata": {}
                    },
                    "created_at": datetime.now(timezone.utc).isoformat()
                }).execute()
            except Exception as e:
                return {"status": "failed_saving_memory", "error": str(e)}
            return {"status": "saved"}
            
        await run_step_with_retry("whatsapp_flow_save_memory", execution_id, tenant_supabase, save_chat_memory, {"phone": phone})

        # Trigger FUP flow safely scheduled after 10 minutes of inactivity (only if enabled for tenant)
        if config.get("fup", True) is False:
            print(f"[FUP Trigger] FUP desativado para client_id={client_id}. Não agendando.")
        else:
            try:
                fup_exec_res = tenant_supabase.table("workflow_executions").insert({
                    "workflow_name": "fup_flow",
                    "status": "PENDING",
                    "input_data": {"client_id": client_id, "phone": phone, "trigger": "post_whatsapp_response", "delay_minutes": 10}
                }).execute()
                if fup_exec_res.data:
                    fup_execution_id = fup_exec_res.data[0]["id"]
                    redis_pool = ctx.get("redis")
                    fup_target_time = datetime.now(timezone.utc) + timedelta(minutes=10)
                    if redis_pool:
                        await redis_pool.enqueue_job(
                            "process_fup_request",
                            client_id,
                            phone,
                            fup_execution_id,
                            1,
                            _defer_until=fup_target_time,
                            _job_id=f"fup:{client_id}:{phone}:1"
                        )
                    else:
                        asyncio.create_task(
                            process_fup_request(
                                ctx=ctx,
                                client_id=client_id,
                                phone=phone,
                                execution_id=fup_execution_id,
                                attempt=1
                            )
                        )
            except Exception as fup_err:
                print(f"[FUP Trigger Warning] Failed to schedule FUP process: {fup_err}")

        # Finish master as SUCCESS
        tenant_supabase.table("workflow_executions").update({
            "status": "SUCCESS",
            "output_data": {"outcome": f"responded_via_{response_type}", "response": output_text},
            "completed_at": datetime.now(timezone.utc).isoformat()
        }).eq("id", execution_id).execute()
        
    except Exception as e:
        # Finish master as FAILED
        tenant_supabase.table("workflow_executions").update({
            "status": "FAILED",
            "error_details": str(e),
            "completed_at": datetime.now(timezone.utc).isoformat()
        }).eq("id", execution_id).execute()
        raise e


# ==========================================
# FUP AGENT WORKFLOW TASKS
# ==========================================

async def execute_scheduled_fup_action(
    ctx: Dict[str, Any],
    client_id: str,
    phone: str,
    action_type: str,
    content: str,
    execution_id: str,
    attempt: int = 1
):
    """
    Executa a ação de FUP previamente agendada no Redis ARQ (_defer_until).
    Ações suportadas: 'agendar_mensagem', 'figurinha', 'ligawhats', 'ligacao'.
    """
    tenant_supabase = ClientDatabaseManager.get_client(client_id)
    config = ClientDatabaseManager.get_client_config(client_id)

    step_name = f"fup_flow_execute_{action_type}"
    
    # 0. Verificação de segurança: se o lead interagiu recentemente, cancela a ação de FUP
    try:
        res_lead = tenant_supabase.table("Leads_Mindflow").select("data ultima msgm").eq("Número", phone).limit(1).execute()
        if res_lead.data and res_lead.data[0].get("data ultima msgm"):
            last_dt = datetime.fromisoformat(res_lead.data[0]["data ultima msgm"])
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - last_dt).total_seconds() < 600:
                print(f"[execute_scheduled_fup_action] Lead {phone} interagiu nos últimos 10 minutos. Cancelando envio agendado de FUP.")
                tenant_supabase.table("workflow_executions").update({
                    "output_data": {"outcome": "cancelled_lead_interacted_recently"},
                    "completed_at": datetime.now(timezone.utc).isoformat()
                }).eq("id", execution_id).execute()
                return {"status": "cancelled", "reason": "lead_interacted_recently"}
    except Exception as check_err:
        print(f"[execute_scheduled_fup_action] Aviso ao checar última mensagem: {check_err}")

    async def do_execute():
        if action_type == "agendar_mensagem":
            res = await send_text(config, phone, content)
            return {"status": "sent", "type": "text", "res": res}

        elif action_type == "audio":
            # Geração de áudio TTS (OpenAI TTS ou Fish Audio) e envio via Z-API
            voice_id = config.get("voice_id") or "nova"
            tts_provider = config.get("tts_provider") or "openai"
            tts_format = config.get("tts_format") or "mp3"
            tts_latency = config.get("tts_latency") or "normal"
            openai_client = ctx["openai"]

            if tts_provider == "fish":
                from services.agent import generate_fish_audio
                try:
                    audio_b64 = await generate_fish_audio(
                        text=content,
                        model_id=voice_id,
                        audio_format=tts_format,
                        latency=tts_latency
                    )
                except Exception as fish_err:
                    print(f"Fallback para OpenAI TTS devido a erro na Fish Audio: {fish_err}")
                    audio_b64 = await generate_tts_audio(openai_client, content, voice="nova")
            else:
                try:
                    audio_b64 = await generate_tts_audio(openai_client, content, voice=voice_id)
                except Exception as openai_err:
                    print(f"Erro na OpenAI com a voz '{voice_id}': {openai_err}. Usando 'nova' como fallback.")
                    audio_b64 = await generate_tts_audio(openai_client, content, voice="nova")

            res = await send_audio(config, phone, audio_b64)
            return {"status": "sent", "type": "audio", "voice": voice_id, "res": res}

        elif action_type == "figurinha":

            # Envio de figurinha / sticker via Z-API
            instance_id = config.get("zapi_instance_id")
            client_token = config.get("zapi_client_token")
            security_token = config.get("zapi_security_token")
            
            if not instance_id or not client_token:
                raise ValueError("Missing Z-API credentials for sticker dispatch.")
                
            url = f"https://api.z-api.io/instances/{instance_id}/token/{client_token}/send-sticker"
            headers = {"Client-Token": security_token} if security_token else {}
            payload = {"phone": phone, "sticker": content}
            
            async with httpx.AsyncClient(timeout=20.0) as client:
                res = await client.post(url, json=payload, headers=headers)
                res.raise_for_status()
                return {"status": "sent", "type": "sticker", "res": res.json()}
                
        elif action_type == "ligawhats":
            # Disparo de chamada via WhatsApp
            url = config.get("pre_call_processing_url") or "https://call-github.bkpxmb.easypanel.host/call"
            api_token = config.get("mindflow_api_token")
            headers = {"X-MindFlow-Token": api_token} if api_token else {}
            payload = {
                "client_id": client_id,
                "numero": phone,
                "canal": "whats",
                "from_workflow": "fup_flow_ligawhats",
                "execution_id": execution_id
            }
            async with httpx.AsyncClient(timeout=15.0) as client:
                res = await client.post(url, json=payload, headers=headers)
                return {"status": "dispatched", "type": "ligawhats", "code": res.status_code}
                
        elif action_type == "ligacao":
            # Disparo de ligação telefônica convencional (Retell / pre_call)
            url = config.get("pre_call_processing_url") or "https://call-github.bkpxmb.easypanel.host/webhook"
            if not url.endswith("/webhook"):
                url = url.rstrip("/") + "/webhook"
            api_token = config.get("mindflow_api_token")
            pre_call_api_key = os.getenv("PRE_CALL_API_KEY", "mf_sk_2026_pre_call_xK9v3Qm7bR4wT1nZ")
            headers = {
                "X-API-Key": pre_call_api_key,
                "Content-Type": "application/json"
            }
            if api_token:
                headers["X-MindFlow-Token"] = api_token
            
            # Recupera dados cadastrais do lead para preencher os campos obrigatórios do pre_call
            try:
                res_lead_call = tenant_supabase.table("Leads_Mindflow").select("Nome, Email").eq("Número", phone).limit(1).execute()
                lead_data_call = res_lead_call.data[0] if res_lead_call.data else {}
            except Exception:
                lead_data_call = {}
                
            lead_name = lead_data_call.get("Nome") or "Cliente"
            lead_email = lead_data_call.get("Email") or f"{phone.replace('+', '')}@mindflow-ia.com"
            agent_id = config.get("agent_id_ligacao_whatsapp") or config.get("agent_id")
            prompt_id = config.get("prompt_id")
            
            payload = {
                "workflow_name": "fup_flow_ligacao",
                "execution_id": execution_id,
                "numero": phone,
                "nome": lead_name,
                "email": lead_email,
                "agent_id": agent_id,
                "Prompt_id": str(prompt_id) if prompt_id else None,
                "contexto": content or "Follow-up de reengajamento via ligação telefônica"
            }
            async with httpx.AsyncClient(timeout=15.0) as client:
                res = await client.post(url, json=payload, headers=headers)
                return {"status": "dispatched", "type": "ligacao", "code": res.status_code, "res": res.text[:200]}
        elif action_type in ("nenhuma", "congelar", "cancelar"):
            return {"status": "completed", "outcome": "cadence_exhausted_or_skipped"}
        else:
            raise ValueError(f"Tipo de ação desconhecido: {action_type}")

    await run_step_with_retry(step_name, execution_id, tenant_supabase, do_execute, {"phone": phone, "action": action_type})

    # 1. Registrar ação executada no histórico de chat para memória contextual do LLM
    if action_type not in ("nenhuma", "congelar", "cancelar"):
        try:
            tenant_supabase.table("n8n_chat_histories").insert({
                "session_id": phone,
                "message": {
                    "type": "ai",
                    "content": f"[Follow-up {action_type} - Tentativa {attempt}]: {content}",
                    "additional_kwargs": {
                        "fup_action": action_type,
                        "attempt": attempt,
                        "execution_id": execution_id
                    },
                    "response_metadata": {}
                },
                "created_at": datetime.now(timezone.utc).isoformat()
            }).execute()
        except Exception as hist_err:
            print(f"[execute_scheduled_fup_action] Aviso ao registrar histórico: {hist_err}")

    # 2. Encadeamento automático da próxima etapa da cadência de FUP
    if action_type not in ("nenhuma", "congelar", "cancelar"):
        max_fup = config.get("quantidade_fup_whats")
        try:
            max_fup = int(max_fup) if max_fup is not None else 3
        except Exception:
            max_fup = 3

        if max_fup <= 0:
            max_fup = 3

        next_attempt = attempt + 1
        if next_attempt <= max_fup:
            redis_pool = ctx.get("redis")
            if redis_pool:
                try:
                    next_exec = tenant_supabase.table("workflow_executions").insert({
                        "workflow_name": "fup_flow",
                        "status": "PENDING",
                        "input_data": {
                            "client_id": client_id,
                            "phone": phone,
                            "trigger": f"fup_cadence_step_{next_attempt}",
                            "previous_action": action_type,
                            "previous_execution_id": execution_id,
                            "attempt": next_attempt
                        }
                    }).execute()

                    if next_exec.data:
                        next_execution_id = next_exec.data[0]["id"]
                        await redis_pool.enqueue_job(
                            "process_fup_request",
                            client_id,
                            phone,
                            next_execution_id,
                            next_attempt
                        )
                        print(f"[execute_scheduled_fup_action] Próxima etapa #{next_attempt} enfileirada no ARQ (ID: {next_execution_id}).")
                except Exception as chain_err:
                    print(f"[execute_scheduled_fup_action] Erro ao encadear próxima etapa #{next_attempt} do FUP: {chain_err}")


async def process_fup_request(
    ctx: Dict[str, Any],
    client_id: str,
    phone: str,
    execution_id: str,
    attempt: int = 1,
    custom_context: Optional[str] = None
):
    """
    Workflow do Agente de FUP (fup_flow):
    1. Leitura de prompt de FUP e permissões do cliente no Supabase.
    2. Processamento do agente LLM determinístico (mini/micro GPT) com 3 retentativas.
    3. Leitura e processamento de resposta em JSON.
    4. Leitura e validação de permissões de uso na tabela client_configurations.
    5. Transformação de output em agendamento de ação no Redis ARQ (_defer_until).
    """
    tenant_supabase = ClientDatabaseManager.get_client(client_id)
    openai_client = ctx["openai"]
    redis_pool = ctx.get("redis")  # ARQ Pool injetado no startup

    # Atualiza status mestre para RUNNING
    tenant_supabase.table("workflow_executions").update({
        "status": "RUNNING",
        "started_at": datetime.now(timezone.utc).isoformat()
    }).eq("id", execution_id).execute()

    try:
        # 0. Gate antecipado: não carrega prompt nem chama LLM se FUP estiver desativado para o cliente
        early_config = ClientDatabaseManager.get_client_config(client_id)
        if early_config.get("fup", True) is False:
            tenant_supabase.table("workflow_executions").update({
                "status": "SUCCESS",
                "output_data": {"outcome": "fup_disabled_for_client"},
                "completed_at": datetime.now(timezone.utc).isoformat()
            }).eq("id", execution_id).execute()
            return

        # 1. Leitura de config no Master e Prompt no Supabase
        async def fetch_prompt_and_config():
            config = ClientDatabaseManager.get_client_config(client_id)
            prompt_id = config.get("prompt_id")
            
            # Buscar prompt específico do cliente
            prompt_text = ""
            if prompt_id:
                try:
                    res_p = master_supabase.table("Prompts").select("Prompt_Text").eq("id", prompt_id).single().execute()
                    if res_p.data:
                        prompt_text = res_p.data.get("Prompt_Text", "")
                except Exception as p_err:
                    print(f"Não foi possível carregar prompt no master: {p_err}")

            if not prompt_text:
                # Tentar buscar no banco do cliente caso exista tabela Prompts
                try:
                    res_tenant_p = tenant_supabase.table("Prompts").select("Prompt_Text").limit(1).execute()
                    if res_tenant_p.data:
                        prompt_text = res_tenant_p.data[0].get("Prompt_Text", "")
                except Exception:
                    pass

            if not prompt_text:
                prompt_text = (
                    "Você é o Agente de Follow-Up (FUP) oficial. "
                    "Analise o histórico recente com o lead e decida qual o melhor próximo contato "
                    "para retomar a negociação de forma humana, consultiva e educada."
                )

            # Buscar dados do Lead
            res_lead = tenant_supabase.table("Leads_Mindflow").select("*").eq("Número", phone).limit(1).execute()
            lead_info = res_lead.data[0] if res_lead.data else {"Número": phone, "Nome": "Cliente"}

            # Buscar histórico recente de conversa
            history = []
            try:
                res_hist = tenant_supabase.table("n8n_chat_histories")\
                    .select("message, id")\
                    .eq("session_id", phone)\
                    .order("id", desc=True)\
                    .limit(10)\
                    .execute()
                for row in reversed(res_hist.data):
                    msg = row.get("message") or {}
                    msg_type = msg.get("type")
                    content = msg.get("content", "")
                    if isinstance(content, dict):
                        content = content.get("output") or content.get("text") or str(content)
                    role = "user" if msg_type == "human" else "assistant"
                    history.append({"role": role, "content": str(content)})
            except Exception:
                history = []

            return {
                "config": config,
                "prompt_text": prompt_text,
                "lead_info": lead_info,
                "history": history
            }

        prep_data = await run_step_with_retry(
            "fup_flow_fetch_prompt_and_config",
            execution_id,
            tenant_supabase,
            fetch_prompt_and_config,
            {"client_id": client_id, "phone": phone}
        )

        config = prep_data["config"]
        system_prompt = prep_data["prompt_text"]
        lead_info = prep_data["lead_info"]
        chat_history = prep_data["history"]

        # 1.1 Verificação de inatividade: se o lead conversou nos últimos 10 minutos, abortar o FUP (salvo custom_context manual)
        if not custom_context:
            async def check_inactivity():
                last_msg_date_str = lead_info.get("data ultima msgm")
                if last_msg_date_str:
                    try:
                        last_dt = datetime.fromisoformat(last_msg_date_str)
                        if last_dt.tzinfo is None:
                            last_dt = last_dt.replace(tzinfo=timezone.utc)
                        diff_seconds = (datetime.now(timezone.utc) - last_dt).total_seconds()
                        # Se interagiu há menos de 10 minutos (600s), aborta
                        if diff_seconds < 600:
                            raise ValueError("LEAD_INTERACTED_RECENTLY")
                    except ValueError as ve:
                        if str(ve) == "LEAD_INTERACTED_RECENTLY":
                            raise ve
                    except Exception:
                        pass
                return {"status": "inactive_confirmed"}

            try:
                await run_step_with_retry(
                    "fup_flow_check_inactivity",
                    execution_id,
                    tenant_supabase,
                    check_inactivity,
                    {"last_msg_time": lead_info.get("data ultima msgm")}
                )
            except ValueError as err:
                if str(err) == "LEAD_INTERACTED_RECENTLY":
                    tenant_supabase.table("workflow_executions").update({
                        "status": "SUCCESS",
                        "output_data": {"outcome": "lead_interacted_recently_skipped"},
                        "completed_at": datetime.now(timezone.utc).isoformat()
                    }).eq("id", execution_id).execute()
                    return

        # Adicionar custom_context ao histórico se informado
        if custom_context:
            chat_history.append({"role": "system", "content": f"Contexto adicional: {custom_context}"})

        # 2 e 3. Processamento do agente LLM determinístico com 3 retentativas
        async def call_fup_llm():
            llm_model = config.get("fallback_llm_model") or "gpt-4o-mini"
            return await generate_fup_decision(
                openai_client,
                system_prompt=system_prompt,
                lead_info=lead_info,
                chat_history=chat_history,
                model=llm_model,
                temperature=0.2,
                max_retries=2,
                attempt=attempt
            )

        fup_decision = await run_step_with_retry(
            "fup_flow_llm_agent",
            execution_id,
            tenant_supabase,
            call_fup_llm,
            {"phone": phone, "model": config.get("fallback_llm_model") or "gpt-4o-mini", "attempt": attempt}
        )

        # 4. Leitura e Validação de Permissões na tabela client_configurations
        async def validate_permissions():
            acao = fup_decision.get("acao")
            is_fup_enabled = config.get("fup", True)  # Se True ou não configurado
            if is_fup_enabled is False:
                raise ValueError("FUP_DISABLED_FOR_CLIENT")

            # Validações por tipo de ação
            if acao == "audio" and config.get("can_send_fup_audio") is False:
                print(f"[FUP] Cliente {client_id} com can_send_fup_audio=False. Fallback para 'agendar_mensagem'.")
                fup_decision["acao"] = "agendar_mensagem"

            elif acao == "ligawhats" and not config.get("fup_ligawhats", False):
                print(f"[FUP] Cliente {client_id} não possui permissão para 'ligawhats'. Fallback para 'agendar_mensagem'.")
                fup_decision["acao"] = "agendar_mensagem"

            elif acao == "ligacao" and not config.get("fup_ligacao", False):
                print(f"[FUP] Cliente {client_id} não possui permissão para 'ligacao'. Fallback para 'agendar_mensagem'.")
                fup_decision["acao"] = "agendar_mensagem"

            return {
                "acao_aprovada": fup_decision["acao"],
                "quando_executar": fup_decision.get("quando_executar"),
                "conteudo": fup_decision.get("conteudo")
            }


        try:
            await run_step_with_retry(
                "fup_flow_validate_permissions",
                execution_id,
                tenant_supabase,
                validate_permissions,
                {"decision": fup_decision}
            )
        except ValueError as err:
            if str(err) == "FUP_DISABLED_FOR_CLIENT":
                tenant_supabase.table("workflow_executions").update({
                    "status": "SUCCESS",
                    "output_data": {"outcome": "fup_disabled_for_client"},
                    "completed_at": datetime.now(timezone.utc).isoformat()
                }).eq("id", execution_id).execute()
                return

        # 5. Transformação de output em agendamento de ação no Redis ARQ (_defer_until)
        async def schedule_redis_action():
            if fup_decision.get("acao") in ("nenhuma", "congelar", "cancelar"):
                return {
                    "status": "completed",
                    "action": "nenhuma",
                    "reason": "cadence_exhausted_or_skipped"
                }

            quando_str = fup_decision.get("quando_executar")
            now_dt = datetime.now(timezone.utc)
            target_dt = None
            if quando_str:
                try:
                    # Converte string ISO para datetime com fuso
                    target_dt = datetime.fromisoformat(quando_str)
                    if target_dt.tzinfo is None:
                        # Se não tiver timezone, assume UTC
                        target_dt = target_dt.replace(tzinfo=timezone.utc)
                except Exception as parse_err:
                    print(f"Erro ao converter data de agendamento: {parse_err}. Executará imediatamente.")
                    target_dt = now_dt
            else:
                target_dt = now_dt

            # Se a data calculada for no passado (ex: LLM gerou data antiga), ajusta para agora
            if target_dt < now_dt:
                print(f"[schedule_redis_action] Data {target_dt} está no passado em relação a {now_dt}. Ajustando para agora.")
                target_dt = now_dt

            # Enfileirar tarefa no ARQ com _defer_until
            job = await redis_pool.enqueue_job(
                "execute_scheduled_fup_action",
                client_id,
                phone,
                fup_decision["acao"],
                fup_decision.get("conteudo") or "",
                execution_id,
                attempt,
                _defer_until=target_dt
            )
            
            job_id = job.job_id if job else "queued"
            return {
                "status": "scheduled",
                "job_id": job_id,
                "scheduled_for": target_dt.isoformat(),
                "action": fup_decision["acao"],
                "attempt": attempt
            }

        schedule_res = await run_step_with_retry(
            "fup_flow_schedule_action",
            execution_id,
            tenant_supabase,
            schedule_redis_action,
            {"target_time": fup_decision.get("quando_executar")}
        )

        # Finalizar master como SUCCESS
        tenant_supabase.table("workflow_executions").update({
            "status": "SUCCESS",
            "output_data": _clean_null_bytes({
                "decision": fup_decision,
                "schedule": schedule_res
            }),
            "completed_at": datetime.now(timezone.utc).isoformat()
        }).eq("id", execution_id).execute()

    except Exception as e:
        safe_err = _clean_null_bytes(str(e))
        tenant_supabase.table("workflow_executions").update({
            "status": "FAILED",
            "error_details": safe_err,
            "completed_at": datetime.now(timezone.utc).isoformat()
        }).eq("id", execution_id).execute()
        raise e


# Startup / Shutdown Hooks
async def startup(ctx):
    openai_key = os.getenv("OPENAI_API_KEY") or os.getenv("Openai_api_key")
    if not openai_key:
        raise ValueError("OPENAI_API_KEY (or Openai_api_key) must be set in the environment")

    if os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY"):
        try:
            from langfuse.openai import AsyncOpenAI as LangfuseAsyncOpenAI
            ctx["openai"] = LangfuseAsyncOpenAI(api_key=openai_key)
        except Exception as e:
            print(f"Warning: Could not initialize Langfuse AsyncOpenAI in worker ({e}). Falling back to standard AsyncOpenAI.")
            ctx["openai"] = AsyncOpenAI(api_key=openai_key)
    else:
        ctx["openai"] = AsyncOpenAI(api_key=openai_key)

    # Injetar pool do Redis no contexto para agendamento de jobs futuros
    redis_url = os.getenv("REDIS_URL", "redis://localhost:6379")
    from arq import create_pool
    ctx["redis"] = await create_pool(RedisSettings.from_dsn(redis_url))

async def shutdown(ctx):
    if "openai" in ctx:
        await ctx["openai"].close()
    if "redis" in ctx and ctx["redis"]:
        await ctx["redis"].close()

# ARQ Worker Settings
class WorkerSettings:
    functions = [
        process_whatsapp_response,
        process_fup_request,
        execute_scheduled_fup_action
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(os.getenv("REDIS_URL", "redis://localhost:6379"))

