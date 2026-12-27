import json
import base64
import io
import httpx
import os
from typing import List, Dict, Any, Optional
from pypdf import PdfReader
from mcp.client.sse import sse_client
from mcp.client.session import ClientSession



def _compact_tool_output(result_text: str, max_chars: int = 4000, max_list_items: int = 10) -> str:
    """
    Compacts MCP tool JSON output without breaking structure:
    - Removes null/empty values that add noise.
    - Caps long arrays to max_list_items, annotating total count.
    - Truncates raw text only if it still exceeds max_chars.
    """
    def _clean(obj: Any) -> Any:
        if isinstance(obj, dict):
            cleaned = {}
            for k, v in obj.items():
                if v is None or v == "" or v == [] or v == {}:
                    continue
                cleaned[k] = _clean(v)
            return cleaned
        if isinstance(obj, list):
            if len(obj) > max_list_items:
                return [_clean(item) for item in obj[:max_list_items]] + [
                    {"_truncated_note": f"{len(obj) - max_list_items} additional items omitted (total: {len(obj)})"}
                ]
            return [_clean(item) for item in obj]
        return obj

    try:
        parsed = json.loads(result_text)
        compacted = json.dumps(_clean(parsed), ensure_ascii=False, separators=(",", ":"))
    except Exception:
        compacted = result_text

    if len(compacted) > max_chars:
        return compacted[:max_chars] + f"... [truncated, original length: {len(compacted)} chars]"
    return compacted


def split_whatsapp_messages(text: str, max_chars: int = 320) -> List[str]:
    """
    Deterministic safety splitter used only when a message bubble exceeds max_chars
    or when a model returns legacy 'output' instead of 'messages'.
    Never cuts words or alters punctuation.
    """
    if not text or not text.strip():
        return []

    paragraphs = [p.strip() for p in text.strip().split("\n\n") if p.strip()]
    chunks: List[str] = []

    for p in paragraphs:
        if len(p) <= max_chars:
            chunks.append(p)
            continue

        current = p
        while len(current) > max_chars:
            window = current[:max_chars]
            split_idx = -1
            for sep in [". ", "! ", "? ", "\n"]:
                idx = window.rfind(sep)
                if idx > split_idx:
                    split_idx = idx + len(sep)
            if split_idx <= 0:
                split_idx = window.rfind(" ")
            if split_idx <= 0:
                split_idx = max_chars
            part = current[:split_idx].strip()
            if part:
                chunks.append(part)
            current = current[split_idx:].strip()
        if current:
            chunks.append(current)

    return chunks if chunks else [text.strip()]


def _normalize_agent_response(data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Normalizes LLM JSON output so both 'messages' (preferred list) and legacy 'output' (string)
    are supported seamlessly without requiring a second LLM call for formatting.
    """
    msg_type = data.get("type", "texto")
    raw_messages = data.get("messages")
    raw_output = data.get("output")

    if isinstance(raw_messages, list):
        cleaned = []
        for item in raw_messages:
            if item and str(item).strip():
                cleaned.extend(split_whatsapp_messages(str(item).strip(), max_chars=320))
        output_text = "\n\n".join(cleaned)
        return {
            "type": msg_type,
            "messages": cleaned,
            "output": output_text
        }

    text = str(raw_output or "").strip()
    split_msgs = split_whatsapp_messages(text, max_chars=320) if text else []
    return {
        "type": msg_type,
        "messages": split_msgs,
        "output": text
    }


def _build_langfuse_kwargs(
    openai_client: Any,
    session_id: Optional[str] = None,
    user_id: Optional[str] = None,
    tags: Optional[List[str]] = None,
    name: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Passes Langfuse tracing kwargs ONLY when using langfuse.openai.AsyncOpenAI,
    avoiding unexpected keyword errors with standard openai.AsyncOpenAI.
    """
    module_name = getattr(type(openai_client), "__module__", "")
    if "langfuse" not in module_name.lower():
        return {}
    kwargs: Dict[str, Any] = {}
    if name:
        kwargs["name"] = name
    if session_id:
        kwargs["session_id"] = session_id
    if user_id:
        kwargs["user_id"] = user_id
    if tags:
        kwargs["tags"] = tags
    return kwargs


async def generate_llm_response(
    openai_client,
    system_prompt: str,
    chat_history: List[Dict[str, str]],
    user_message: str,
    model: str = "gpt-4o",
    temperature: float = 0.8,
    fallback_model: str = "gpt-4o-mini",
    fallback_temperature: float = 0.7,
    max_tokens: int = 800,
    session_id: Optional[str] = None,
    user_id: Optional[str] = None,
    tags: Optional[List[str]] = None
) -> Dict[str, Any]:
    """
    Generates structured response from OpenAI (type: texto/audio, messages: list of short bubbles).
    Attempts primary model and falls back to fallback_model if it fails.
    """
    # Append structured output instructions to prompt
    json_instructions = (
        "\n\nVocê deve obrigatoriamente responder em formato JSON válido contendo exatamente as seguintes chaves:\n"
        "{\n"
        '  "type": "texto" ou "audio",\n'
        '  "messages": ["Mensagem 1 curta e natural", "Mensagem 2 se necessário"]\n'
        "}\n"
        "Regras para o array 'messages':\n"
        "- Quando 'type' for 'texto', divida em balões curtos, naturais e humanizados para WhatsApp (ideal até 240 caracteres cada), usando apenas um asterisco '*' para negrito.\n"
        "- Quando 'type' for 'audio', coloque o texto completo falado em um único item no array."
    )
    
    messages = [
        {"role": "system", "content": system_prompt + json_instructions}
    ]
    
    # Append conversation history (limited to last 10 turns)
    for msg in chat_history[-10:]:
        messages.append({"role": msg["role"], "content": msg["content"]})
        
    messages.append({"role": "user", "content": user_message})

    lf_kwargs = _build_langfuse_kwargs(
        openai_client, session_id=session_id, user_id=user_id, tags=tags, name="whatsapp_llm_response"
    )

    try:
        response = await openai_client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format={"type": "json_object"},
            **lf_kwargs
        )
    except Exception as primary_error:
        # Fallback to fallback_model
        print(f"Primary model {model} failed: {primary_error}. Falling back to {fallback_model}.")
        response = await openai_client.chat.completions.create(
            model=fallback_model,
            messages=messages,
            temperature=fallback_temperature,
            max_tokens=max_tokens,
            response_format={"type": "json_object"},
            **lf_kwargs
        )
    
    try:
        content = response.choices[0].message.content
        return _normalize_agent_response(json.loads(content))
    except Exception as e:
        # Fallback in case of parse error
        return _normalize_agent_response({
            "type": "texto",
            "output": response.choices[0].message.content or ""
        })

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

    json_instructions = (
        f"\n\n### INSTRUÇÃO CRÍTICA DE FORMATO DE RESPOSTA:\n"
        f"Data/hora atual de referência: {now_br_str} (Horário de Brasília).\n"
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

    for attempt in range(1, max_retries + 1):
        try:
            response = await openai_client.chat.completions.create(
                model=model,
                messages=messages_to_send,
                temperature=temperature,
                response_format={"type": "json_object"}
            )
            raw_content = response.choices[0].message.content or ""
            decision = json.loads(raw_content)

            # Validações semânticas
            if "acao" not in decision or decision["acao"] not in valid_actions:
                raise ValueError(f"Campo 'acao' inválido ou ausente. Recebido: {decision.get('acao')}. Válidos: {list(valid_actions)}")
            if "quando_executar" not in decision or not decision["quando_executar"]:
                raise ValueError("Campo 'quando_executar' obrigatório não fornecido no JSON.")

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
    tenant_supabase: Any = None,
    max_tokens: int = 1000,
    max_tool_iterations: int = 5,
    session_id: Optional[str] = None,
    user_id: Optional[str] = None,
    tags: Optional[List[str]] = None
) -> Dict[str, Any]:
    """
    Generates a response from OpenAI with MCP Tool Calling support.
    Connects to one or multiple MCP SSE URLs via AsyncExitStack, fetches tools,
    loops up to max_tool_iterations with compacted tool payloads, and records
    tool execution steps in workflow_step_executions.
    """
    json_instructions = (
        "\n\nQuando você terminar de usar ferramentas ou quiser enviar uma mensagem final ao usuário, "
        "você deve obrigatoriamente responder em formato JSON válido contendo exatamente as seguintes chaves:\n"
        "{\n"
        '  "type": "texto" ou "audio",\n'
        '  "messages": ["Mensagem 1 curta e natural", "Mensagem 2 se necessário"]\n'
        "}\n"
        "Regras para o array 'messages':\n"
        "- Quando 'type' for 'texto', divida em balões curtos, naturais e humanizados para WhatsApp (ideal até 240 caracteres cada), usando apenas um asterisco '*' para negrito.\n"
        "- Quando 'type' for 'audio', coloque o texto completo falado em um único item no array."
    )
    
    messages = [{"role": "system", "content": system_prompt + json_instructions}]
    
    for msg in chat_history[-10:]:
        messages.append({"role": msg["role"], "content": msg["content"]})
        
    messages.append({"role": "user", "content": user_message})

    # Track executed tools for EDW observability
    executed_tool_calls: List[Dict[str, Any]] = []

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

            iteration = 0
            while True:
                iteration += 1
                force_final = iteration > max_tool_iterations
                kwargs = {
                    "model": model,
                    "messages": messages,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                    "response_format": {"type": "json_object"}
                }
                kwargs.update(_build_langfuse_kwargs(
                    openai_client,
                    session_id=session_id,
                    user_id=user_id,
                    tags=tags,
                    name=f"whatsapp_llm_mcp_iter_{iteration}"
                ))
                if openai_tools:
                    kwargs["tools"] = openai_tools
                    kwargs["tool_choice"] = "none" if force_final else "auto"

                if force_final:
                    print(f"[MCP Guardrail] max_tool_iterations ({max_tool_iterations}) atingido. Forçando resposta final ao usuário.")

                response = await openai_client.chat.completions.create(**kwargs)
                msg = response.choices[0].message

                if msg.tool_calls and not force_final:
                    messages.append(msg.model_dump(exclude_none=True))
                    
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

                        compacted_result = _compact_tool_output(result_text, max_chars=4000, max_list_items=10)
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tool_call.id,
                            "content": compacted_result
                        })
                else:
                    content = msg.content
                    try:
                        res_json = _normalize_agent_response(json.loads(content))
                        if executed_tool_calls:
                            res_json["tool_calls"] = executed_tool_calls
                        return res_json
                    except json.JSONDecodeError:
                        res_json = _normalize_agent_response({
                            "type": "texto",
                            "output": content or ""
                        })
                        if executed_tool_calls:
                            res_json["tool_calls"] = executed_tool_calls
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

