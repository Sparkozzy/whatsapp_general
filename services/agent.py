import json
import base64
import io
import httpx
import os
from typing import List, Dict, Any, Optional
from pypdf import PdfReader
from mcp.client.sse import sse_client
from mcp.client.session import ClientSession
from services.openai_cost_tracker import extract_usage_from_response, merge_usage

def sanitize_openai_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Validates and cleans message history for OpenAI API:
    1. Ensures messages with role 'tool' are preceded by an assistant message with matching tool_calls.
    2. Ensures assistant messages with tool_calls are followed by their corresponding tool responses.
    3. Removes orphaned tool messages or assistant tool_calls that would cause 400 Bad Request.
    """
    cleaned: List[Dict[str, Any]] = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        role = msg.get("role")
        
        # If it is a tool message without preceding assistant tool_calls in cleaned, skip it
        if role == "tool":
            tool_id = msg.get("tool_call_id")
            has_matching_call = False
            for prev in reversed(cleaned):
                if prev.get("role") == "assistant":
                    prev_calls = [tc.get("id") for tc in (prev.get("tool_calls") or [])]
                    if tool_id in prev_calls:
                        has_matching_call = True
                    break
            if has_matching_call:
                cleaned.append(msg)
            i += 1
            continue

        # If it is an assistant message with tool_calls
        if role == "assistant" and msg.get("tool_calls"):
            expected_ids = {tc.get("id") for tc in msg.get("tool_calls") if tc.get("id")}
            j = i + 1
            tool_responses = []
            found_ids = set()
            while j < len(messages) and messages[j].get("role") == "tool":
                tid = messages[j].get("tool_call_id")
                if tid in expected_ids:
                    tool_responses.append(messages[j])
                    found_ids.add(tid)
                j += 1
            
            if expected_ids and expected_ids == found_ids:
                cleaned.append(msg)
                cleaned.extend(tool_responses)
                i = j
                continue
            else:
                # Discard orphaned assistant tool call
                i += 1
                continue

        cleaned.append(msg)
        i += 1

    return cleaned


async def generate_llm_response(
    openai_client,
    system_prompt: str,
    chat_history: List[Dict[str, str]],
    user_message: str,
    model: str = "gpt-4",
    temperature: float = 0.8,
    fallback_model: str = "gpt-4o-mini",
    fallback_temperature: float = 0.7
) -> Dict[str, Any]:
    """
    Generates structured response from OpenAI (type: text/audio, output: message content).
    Attempts primary model and falls back to fallback_model if it fails.
    """
    # Append structured output instructions to prompt
    json_instructions = (
        "\n\nVocê deve obrigatoriamente responder em formato JSON válido contendo exatamente as seguintes chaves:\n"
        "{\n"
        '  "type": "texto" ou "audio",\n'
        '  "output": "A mensagem de resposta a ser enviada ao usuário"\n'
        "}"
    )
    
    messages = [
        {"role": "system", "content": system_prompt + json_instructions}
    ]
    
    # Append conversation history (preserving valid tool structure and avoiding orphaned tool calls)
    history_to_append = sanitize_openai_messages(chat_history[-10:])
    for msg in history_to_append:
        m = {"role": msg["role"], "content": msg["content"]}
        if "tool_calls" in msg:
            m["tool_calls"] = msg["tool_calls"]
        if "tool_call_id" in msg:
            m["tool_call_id"] = msg["tool_call_id"]
        if "name" in msg:
            m["name"] = msg["name"]
        messages.append(m)
        
    messages.append({"role": "user", "content": user_message})

    used_model = model
    try:
        response = await openai_client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=temperature,
            response_format={"type": "json_object"}
        )
    except Exception as primary_error:
        # Fallback to fallback_model
        print(f"Primary model {model} failed: {primary_error}. Falling back to {fallback_model}.")
        used_model = fallback_model
        response = await openai_client.chat.completions.create(
            model=fallback_model,
            messages=messages,
            temperature=fallback_temperature,
            response_format={"type": "json_object"}
        )

    usage_info = extract_usage_from_response(response, fallback_model=used_model)
    try:
        content = response.choices[0].message.content
        res = json.loads(content)
        if isinstance(res, dict):
            res["_usage"] = usage_info
        return res
    except Exception as e:
        # Fallback in case of parse error
        return {
            "type": "texto",
            "output": response.choices[0].message.content or "",
            "_usage": usage_info,
        }

async def generate_fup_decision(
    openai_client,
    system_prompt: str,
    lead_info: Dict[str, Any],
    chat_history: List[Dict[str, str]],
    model: str = "gpt-4o-mini",
    temperature: float = 0.2,
    max_retries: int = 3,
    attempt: int = 1
) -> Dict[str, Any]:
    """
    Executa o agente LLM determinístico de Follow-up (FUP).
    Garante que a resposta saia estritamente em JSON com as chaves:
    acao ('agendar_mensagem', 'audio', 'figurinha', 'ligawhats', 'ligacao', 'nenhuma'),
    quando_executar (ISO 8601 com fuso), conteudo e justificativa.
    Aplica até 3 retentativas caso ocorra erro de formatação ou campos ausentes.
    """
    valid_actions = {"agendar_mensagem", "audio", "figurinha", "ligawhats", "ligacao", "nenhuma"}
    
    from datetime import datetime, timezone
    now_utc = datetime.now(timezone.utc)
    # Formato de data e hora em Brasília (UTC-3)
    from datetime import timedelta
    now_br = now_utc.astimezone(timezone(timedelta(hours=-3)))
    now_br_str = now_br.strftime("%Y-%m-%d %H:%M:%S")

    # Mapeamento do dia da semana em português
    dias_semana = {
        0: "Segunda-feira",
        1: "Terça-feira",
        2: "Quarta-feira",
        3: "Quinta-feira",
        4: "Sexta-feira",
        5: "Sábado",
        6: "Domingo"
    }
    dia_semana_nome = dias_semana.get(now_br.weekday(), "")

    json_instructions = (
        f"\n\n### INSTRUÇÃO CRÍTICA DE FORMATO DE RESPOSTA:\n"
        f"Data/hora atual de referência: {dia_semana_nome}, {now_br_str} (Horário de Brasília).\n"
        f"ATENÇÃO AO CALENDÁRIO: Sábado e Domingo NÃO são dias úteis. "
        f"Se for agendar para o próximo dia útil, lembre-se: após Sexta-feira, Sábado ou Domingo, o próximo dia útil é sempre SEGUNDA-FEIRA.\n"
        f"Tentativa atual da régua de follow-up: Tentativa {attempt}.\n"
        "Você é um agente de follow-up (FUP). Você deve responder ESTRITAMENTE em formato JSON válido.\n"
        "As opções válidas para o campo 'acao' são EXATAMENTE uma das opções abaixo:\n"
        "1. 'agendar_mensagem' (enviar mensagem de texto no WhatsApp)\n"
        "2. 'audio' (enviar mensagem de áudio sintetizado no WhatsApp)\n"
        "3. 'figurinha' (enviar figurinha de reação/reengajamento)\n"
        "4. 'ligawhats' (iniciar chamada de voz/áudio no WhatsApp)\n"
        "5. 'ligacao' (ligação telefônica padrão)\n"
        "6. 'nenhuma' (caso a régua de follow-up já tenha se esgotado ou nenhuma ação deva ser realizada)\n\n"
        "O schema JSON obrigatório é:\n"
        "{\n"
        '  "acao": "agendar_mensagem" | "audio" | "figurinha" | "ligawhats" | "ligacao" | "nenhuma",\n'
        f'  "quando_executar": "YYYY-MM-DDTHH:MM:SS-03:00",\n'
        '  "conteudo": "Texto da mensagem (para texto ou áudio) ou identificador/descrição do sticker",\n'
        '  "justificativa": "Motivo da escolha desta ação e horário com base no histórico do lead"\n'
        "}\n"
        "IMPORTANTE: O campo 'quando_executar' DEVE ser uma data/hora no FUTURO em relação à data atual, ou momento presente, com o offset do fuso horário (ex: -03:00 para Brasília). NUNCA defina datas no passado."
    )


    last_msg_raw = lead_info.get("data ultima msgm")
    last_msg_br = "N/A"
    if last_msg_raw:
        try:
            last_dt = datetime.fromisoformat(str(last_msg_raw))
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            last_dt_br = last_dt.astimezone(timezone(timedelta(hours=-3)))
            last_msg_br = last_dt_br.strftime("%Y-%m-%d %H:%M:%S (Horário de Brasília)")
        except Exception:
            last_msg_br = str(last_msg_raw)

    base_messages = [
        {"role": "system", "content": system_prompt + json_instructions}
    ]

    # Contexto do Lead
    context_str = (
        f"Dados do Lead:\n"
        f"- Nome: {lead_info.get('Nome', 'Desconhecido')}\n"
        f"- Telefone: {lead_info.get('Número', '')}\n"
        f"- Etapa: {lead_info.get('Etapa CRM', 'N/A')}\n"
        f"- Última Interação do Lead (Início do silêncio): {last_msg_br}\n"
        f"- Etapa da Cadência de FUP: Tentativa {attempt}"
    )
    base_messages.append({"role": "system", "content": context_str})

    # Histórico de Conversa
    for msg in chat_history[-10:]:
        base_messages.append({"role": msg["role"], "content": msg["content"]})

    base_messages.append({
        "role": "user",
        "content": (
            f"Esta é a etapa #{attempt} da régua de follow-up (FUP) para este lead. "
            f"Consulte a régua de tentativas definida no prompt especificamente para a Tentativa {attempt} (ou próxima etapa cabível). "
            f"Analise o histórico recente (identificando quais ações já foram tomadas) e decida a ação de follow-up para a Tentativa {attempt}, "
            "horário ideal de execução e conteúdo correspondente. Responda apenas com o JSON."
        )
    })

    last_error = None
    messages_to_send = list(base_messages)
    acc_usage = None

    for attempt in range(1, max_retries + 1):
        try:
            response = await openai_client.chat.completions.create(
                model=model,
                messages=messages_to_send,
                temperature=temperature,
                response_format={"type": "json_object"}
            )
            acc_usage = merge_usage(acc_usage, extract_usage_from_response(response, fallback_model=model))
            raw_content = response.choices[0].message.content or ""
            decision = json.loads(raw_content)

            # Validações semânticas
            if "acao" not in decision or decision["acao"] not in valid_actions:
                raise ValueError(f"Campo 'acao' inválido ou ausente. Recebido: {decision.get('acao')}. Válidos: {list(valid_actions)}")
            if "quando_executar" not in decision or not decision["quando_executar"]:
                raise ValueError("Campo 'quando_executar' obrigatório não fornecido no JSON.")

            decision["_usage"] = acc_usage
            return decision

        except Exception as err:
            last_error = err
            print(f"[generate_fup_decision] Tentativa {attempt}/{max_retries} falhou: {err}")
            if attempt < max_retries:
                # Alimenta o modelo com a mensagem de correção para a próxima tentativa
                messages_to_send.append({
                    "role": "user",
                    "content": f"Sua resposta anterior não atendeu aos critérios ou gerou erro: {str(err)}. Por favor, corrija e forneça estritamente o JSON com as chaves 'acao', 'quando_executar', 'conteudo' e 'justificativa'."
                })

    raise ValueError(f"Falha ao gerar decisão de FUP válida após {max_retries} tentativas: {last_error}")


async def format_text_response(openai_client, text_to_format: str) -> List[str]:
    """
    Uses OpenAI to format/split a response text into natural, humanized chunks (max 240 chars each).
    """
    system_message = (
        "Você é um assistente especializado em formatação de mensagens para WhatsApp.\n"
        "Sua tarefa é receber uma mensagem do usuário e dividi-la em mensagens curtas, naturais e humanizadas.\n"
        "Regras:\n"
        "- Divida as mensagens em parágrafos que façam sentido de forma independente.\n"
        "- Cada parte não deve ser excessivamente longa (de preferência menor que 240 caracteres).\n"
        "- Não gere mensagens vazias.\n"
        "- Adicione quebras de linhas (\\n\\n) após pontos finais dentro de cada bloco.\n"
        "- Use apenas um asterisco '*' para negrito (exemplo: *negrito*), nunca dois.\n"
        "Responda apenas em formato JSON com o seguinte schema:\n"
        "{\n"
        '  "mensagens": ["Mensagem 1", "Mensagem 2", "Mensagem 3"]\n'
        "}"
    )

    response = await openai_client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {"role": "system", "content": system_message},
            {"role": "user", "content": f"Formate a mensagem:\n{text_to_format}"}
        ],
        temperature=0.3,
        response_format={"type": "json_object"}
    )

    try:
        content = response.choices[0].message.content
        data = json.loads(content)
        mensagens_cruas = data.get("mensagens", [text_to_format])
        
        # Limpa espaços em branco e quebras de linha no final/começo, e descarta balões 100% vazios
        mensagens_limpas = [msg.strip() for msg in mensagens_cruas if msg and msg.strip()]
        
        return mensagens_limpas if mensagens_limpas else [text_to_format.strip()]
    except Exception:
        # Fallback to single text if JSON fails
        return [text_to_format.strip()]

async def generate_tts_audio(openai_client, text: str, voice: str = "nova") -> str:
    """
    Generates speech audio from text using OpenAI TTS, returning base64 encoding.
    """
    response = await openai_client.audio.speech.create(
        model="tts-1",
        voice=voice,
        input=text
    )
    # Read binary bytes
    audio_bytes = response.content
    return base64.b64encode(audio_bytes).decode("utf-8")

async def analyze_image(openai_client, image_url: str, caption: Optional[str] = None) -> str:
    """
    Analyzes/describes an image using GPT-4o-mini Vision API.
    Returns a text description (including OCR and visual analysis) to be buffered.
    """
    system_message = (
        "Você é um assistente de IA especializado em visão computacional e transcrição de imagens (OCR).\n"
        "Sua tarefa é analisar a imagem fornecida e descrever seu conteúdo de forma clara, precisa e objetiva.\n"
        "Regras:\n"
        "- Identifique e descreva elementos chave: textos (faça a leitura/OCR completa de documentos ou telas), "
        "comprovantes de pagamento, valores, datas, nomes, produtos, tabelas ou objetos visuais relevantes.\n"
        "- Responda apenas com a descrição objetiva do conteúdo da imagem em português.\n"
        "- Seja direto e conciso, focando no que é importante para o atendimento de um agente comercial/jurídico.\n"
    )

    messages = [
        {"role": "system", "content": system_message},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Analise a imagem a seguir e descreva detalhadamente todo o seu conteúdo (textos/OCR, dados, comprovantes, objetos):"},
                {"type": "image_url", "image_url": {"url": image_url}}
            ]
        }
    ]

    try:
        response = await openai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=messages,
            max_tokens=600,
            temperature=0.2
        )
        description = response.choices[0].message.content or "Imagem recebida (sem descrição legível disponível)."
    except Exception as e:
        print(f"Failed to analyze image with vision model: {e}")
        description = "Imagem enviada pelo usuário (falha ao extrair detalhes visuais)."

    if caption and caption.strip():
        return f"[Imagem: {description} | Legenda enviada com a foto: {caption.strip()}]"
    else:
        return f"[Imagem: {description}]"

from contextlib import AsyncExitStack
from datetime import datetime, timezone

async def generate_llm_response_with_mcp(
    openai_client,
    system_prompt: str,
    chat_history: List[Dict[str, str]],
    user_message: str,
    mcp_urls: List[str],
    mcp_api_key: Optional[str] = None,
    model: str = "gpt-4o",
    temperature: float = 0.8,
    execution_id: Optional[str] = None,
    tenant_supabase: Any = None
) -> Dict[str, Any]:
    """
    Generates a response from OpenAI with MCP Tool Calling support.
    Connects to one or multiple MCP SSE URLs via AsyncExitStack, fetches tools,
    loops until the agent finishes, and records tool execution steps in workflow_step_executions.
    """
    json_instructions = (
        "\n\nQuando você terminar de usar ferramentas ou quiser enviar uma mensagem final ao usuário, "
        "você deve obrigatoriamente responder em formato JSON válido contendo exatamente as seguintes chaves:\n"
        "{\n"
        '  "type": "texto" ou "audio",\n'
        '  "output": "A mensagem de resposta a ser enviada ao usuário"\n'
        "}"
    )
    
    messages = [{"role": "system", "content": system_prompt + json_instructions}]
    
    # Append conversation history (preserving valid tool structure and avoiding orphaned tool calls)
    history_to_append = sanitize_openai_messages(chat_history[-10:])
    for msg in history_to_append:
        m = {"role": msg["role"], "content": msg["content"]}
        if "tool_calls" in msg:
            m["tool_calls"] = msg["tool_calls"]
        if "tool_call_id" in msg:
            m["tool_call_id"] = msg["tool_call_id"]
        if "name" in msg:
            m["name"] = msg["name"]
        messages.append(m)
        
    messages.append({"role": "user", "content": user_message})

    # Track executed tools for EDW observability
    executed_tool_calls: List[Dict[str, Any]] = []
    # Track raw intermediate messages (assistant tool calls and tool responses) for memory persistence
    raw_intermediate_steps: List[Dict[str, Any]] = []

    # Prepare SSE headers
    headers = {}
    if mcp_api_key:
        headers["Authorization"] = f"Bearer {mcp_api_key}"

    # Ensure mcp_urls is a list
    if isinstance(mcp_urls, str):
        mcp_urls = [mcp_urls]

    # Track MCP connection step in Supabase EDW
    step_conn_id = None
    if tenant_supabase and execution_id:
        try:
            step_exec = tenant_supabase.table("workflow_step_executions").insert({
                "execution_id": execution_id,
                "step_name": "whatsapp_flow_mcp_connection",
                "status": "RUNNING",
                "attempt": 1,
                "input_data": {"mcp_urls": mcp_urls},
                "started_at": datetime.now(timezone.utc).isoformat()
            }).execute()
            if step_exec.data:
                step_conn_id = step_exec.data[0]["id"]
        except Exception as db_err:
            print(f"Aviso: Não foi possível registrar início da conexão MCP no Supabase ({db_err})")

    try:
        async with AsyncExitStack() as stack:
            session_tool_map: Dict[str, ClientSession] = {}
            openai_tools = []

            for url in mcp_urls:
                if not url or not isinstance(url, str):
                    continue
                try:
                    streams = await stack.enter_async_context(sse_client(url, headers=headers))
                    session = await stack.enter_async_context(ClientSession(*streams))
                    await session.initialize()
                    tools_result = await session.list_tools()
                    
                    for tool in tools_result.tools:
                        session_tool_map[tool.name] = session
                        openai_tools.append({
                            "type": "function",
                            "function": {
                                "name": tool.name,
                                "description": tool.description or "",
                                "parameters": tool.inputSchema
                            }
                        })
                except Exception as conn_err:
                    print(f"Error connecting to MCP server at {url}: {conn_err}")

            if not session_tool_map:
                print("No MCP tools available from configured mcp_urls. Falling back to normal response.")
                if tenant_supabase and step_conn_id:
                    try:
                        tenant_supabase.table("workflow_step_executions").update({
                            "status": "FAILED",
                            "error_details": f"Nenhuma ferramenta MCP foi carregada das URLs: {mcp_urls}",
                            "completed_at": datetime.now(timezone.utc).isoformat()
                        }).eq("id", step_conn_id).execute()
                    except Exception:
                        pass
                return await generate_llm_response(
                    openai_client, system_prompt, chat_history, user_message, model=model, temperature=temperature
                )

            if tenant_supabase and step_conn_id:
                try:
                    tenant_supabase.table("workflow_step_executions").update({
                        "status": "SUCCESS",
                        "output_data": {"loaded_tools": list(session_tool_map.keys())},
                        "completed_at": datetime.now(timezone.utc).isoformat()
                    }).eq("id", step_conn_id).execute()
                except Exception:
                    pass

            acc_usage = None
            while True:
                kwargs = {
                    "model": model,
                    "messages": messages,
                    "temperature": temperature,
                    "response_format": {"type": "json_object"}
                }
                if openai_tools:
                    kwargs["tools"] = openai_tools
                    kwargs["tool_choice"] = "auto"

                response = await openai_client.chat.completions.create(**kwargs)
                acc_usage = merge_usage(acc_usage, extract_usage_from_response(response, fallback_model=model))
                msg = response.choices[0].message

                if msg.tool_calls:
                    assistant_msg_dict = msg.model_dump(exclude_none=True)
                    messages.append(assistant_msg_dict)
                    raw_intermediate_steps.append(assistant_msg_dict)
                    
                    for tool_call in msg.tool_calls:
                        tool_name = tool_call.function.name
                        session = session_tool_map.get(tool_name)
                        step_id = None
                        args = {}
                        
                        try:
                            args = json.loads(tool_call.function.arguments)
                        except Exception:
                            args = {"raw_arguments": tool_call.function.arguments}

                        print(f"Calling MCP tool '{tool_name}' with args: {args}")

                        # 1. Registrar início do step da Tool no Supabase EDW (workflow_step_executions)
                        if tenant_supabase and execution_id:
                            try:
                                step_name = f"whatsapp_flow_tool_{tool_name}"
                                step_exec = tenant_supabase.table("workflow_step_executions").insert({
                                    "execution_id": execution_id,
                                    "step_name": step_name,
                                    "status": "RUNNING",
                                    "attempt": 1,
                                    "input_data": args,
                                    "started_at": datetime.now(timezone.utc).isoformat()
                                }).execute()
                                if step_exec.data:
                                    step_id = step_exec.data[0]["id"]
                            except Exception as db_err:
                                print(f"Aviso: Não foi possível registrar início da tool MCP no Supabase ({db_err})")

                        # 2. Executar a tool no servidor MCP
                        try:
                            if not session:
                                raise ValueError(f"No active session for tool '{tool_name}'")
                            result = await session.call_tool(tool_name, arguments=args)
                            result_text = "\n".join([c.text for c in result.content if c.type == "text"])

                            # Registrar sucesso no Supabase EDW
                            if tenant_supabase and step_id:
                                try:
                                    try:
                                        output_data = json.loads(result_text)
                                    except Exception:
                                        output_data = {"result": result_text}

                                    tenant_supabase.table("workflow_step_executions").update({
                                        "status": "SUCCESS",
                                        "output_data": output_data,
                                        "completed_at": datetime.now(timezone.utc).isoformat()
                                    }).eq("id", step_id).execute()
                                except Exception as db_err:
                                    print(f"Aviso: Não foi possível registrar sucesso da tool no Supabase ({db_err})")

                            executed_tool_calls.append({
                                "tool": tool_name,
                                "input": args,
                                "output": result_text
                            })

                        except Exception as tool_err:
                            result_text = f"Error calling tool: {tool_err}"
                            print(result_text)

                            # Registrar falha no Supabase EDW
                            if tenant_supabase and step_id:
                                try:
                                    tenant_supabase.table("workflow_step_executions").update({
                                        "status": "FAILED",
                                        "error_details": str(tool_err),
                                        "completed_at": datetime.now(timezone.utc).isoformat()
                                    }).eq("id", step_id).execute()
                                except Exception as db_err:
                                    print(f"Aviso: Não foi possível registrar falha da tool no Supabase ({db_err})")

                            executed_tool_calls.append({
                                "tool": tool_name,
                                "input": args,
                                "error": str(tool_err)
                            })

                        tool_msg_dict = {
                            "role": "tool",
                            "tool_call_id": tool_call.id,
                            "name": tool_name,
                            "content": result_text
                        }
                        messages.append(tool_msg_dict)
                        raw_intermediate_steps.append(tool_msg_dict)
                else:
                    content = msg.content
                    try:
                        res_json = json.loads(content)
                        if executed_tool_calls:
                            res_json["tool_calls"] = executed_tool_calls
                        if raw_intermediate_steps:
                            res_json["intermediate_steps"] = raw_intermediate_steps
                        if acc_usage:
                            res_json["_usage"] = acc_usage
                        return res_json
                    except json.JSONDecodeError:
                        res_json = {
                            "type": "texto",
                            "output": content or ""
                        }
                        if executed_tool_calls:
                            res_json["tool_calls"] = executed_tool_calls
                        if raw_intermediate_steps:
                            res_json["intermediate_steps"] = raw_intermediate_steps
                        if acc_usage:
                            res_json["_usage"] = acc_usage
                        return res_json
    except Exception as e:
        print(f"Error in MCP loop: {e}. Falling back to normal response.")
        return await generate_llm_response(
            openai_client, system_prompt, chat_history, user_message, model=model, temperature=temperature
        )


async def summarize_pdf_first_page(
    openai_client,
    file_url: str,
    file_name: Optional[str] = None,
    caption: Optional[str] = None
) -> str:
    """
    Downloads PDF, extracts text from page 1 using pypdf, and uses gpt-4o-mini to generate
    document classification and brief summary for the main agent.
    """
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(file_url, follow_redirects=True, timeout=15.0)
            response.raise_for_status()
            pdf_bytes = response.content

        reader = PdfReader(io.BytesIO(pdf_bytes))
        if len(reader.pages) == 0:
            return f"[Documento PDF recebido: {file_name or 'arquivo.pdf'} | PDF sem páginas legíveis]"

        # Extract text ONLY from page 1 (index 0)
        first_page_text = (reader.pages[0].extract_text() or "").strip()

        if not first_page_text:
            return (
                f"[Documento PDF recebido: {file_name or 'arquivo.pdf'} | "
                f"Primeira página vazia ou sem camada de texto legível (imagem escaneada)]"
            )

        # Truncate text if excessively long (max 3000 chars for page 1)
        truncated_text = first_page_text[:3000]

        system_prompt = (
            "Você é um assistente encarregado de analisar a primeira página de um documento em PDF recebido via WhatsApp.\n"
            "Sua tarefa é:\n"
            "1. Identificar o tipo do documento (ex: CNH, RG, Fatura, Contrato, Comprovante de Residência, Holerite, etc.).\n"
            "2. Fazer um resumo curto, preciso e objetivo das informações e dados principais presentes APENAS nesta primeira página (ex: nomes, datas, valores, assunto).\n\n"
            "Formato de resposta desejado:\n"
            "Tipo: <TIPO DO DOCUMENTO>\n"
            "Resumo: <RESUMO CONCISO DA PÁGINA 1>"
        )

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Texto extraído da primeira página do PDF ({file_name or 'documento.pdf'}):\n\n{truncated_text}"}
        ]

        if openai_client:
            llm_res = await openai_client.chat.completions.create(
                model="gpt-4o-mini",
                messages=messages,
                temperature=0.2,
                max_tokens=300
            )
            summary_result = llm_res.choices[0].message.content or "Não foi possível resumir a página."
        else:
            summary_result = f"Texto da 1ª página: {truncated_text[:200]}..."

        output_parts = [
            f"[Documento PDF Recebido (Primeira Página Extraída) | Arquivo: {file_name or 'documento.pdf'}]",
            summary_result
        ]
        if caption and caption.strip():
            output_parts.append(f"Legenda enviada pelo usuário com o PDF: {caption.strip()}")

        return "\n\n".join(output_parts)

    except Exception as e:
        print(f"Error summarizing PDF first page: {e}")
        fallback_parts = [f"[Documento PDF recebido | Arquivo: {file_name or 'documento.pdf'}]"]
        if caption and caption.strip():
            fallback_parts.append(f"Legenda enviada: {caption.strip()}")
        return " | ".join(fallback_parts)


async def generate_fish_audio(text: str, model_id: str, audio_format: str = "mp3", latency: str = "normal") -> str:
    """
    Gera áudio super realista usando a Fish Audio (via API V1).
    Usa a chave FISH_AUDIO_API_KEY das variáveis de ambiente (.env).
    """
    api_key = os.getenv("FISH_AUDIO_API_KEY")
    if not api_key:
        raise ValueError("FISH_AUDIO_API_KEY não configurada no ambiente.")
        
    url = "https://api.fish.audio/v1/tts"
    
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    
    payload = {
        "text": text,
        "reference_id": model_id,
        "model": "s2.1-pro",
        "format": audio_format,
        "latency": latency
    }
    
    async with httpx.AsyncClient() as client:
        response = await client.post(url, json=payload, headers=headers, timeout=20.0)
        
        # Fallback de logs em caso de erro na Fish Audio
        if response.status_code != 200:
            print(f"Erro na Fish Audio: {response.text}")
            response.raise_for_status()
            
        audio_bytes = response.content
        return base64.b64encode(audio_bytes).decode("utf-8")

