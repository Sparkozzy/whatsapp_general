from pydantic import BaseModel, Field, ConfigDict, model_validator
from typing import Optional, Dict, Any

# Z-API Webhook Schema
class ZApiFile(BaseModel):
    url: Optional[str] = None
    publicUrl: Optional[str] = None
    fileName: Optional[str] = None
    name: Optional[str] = None

class ZApiDetails(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    
    sender_from: str = Field(alias="from")
    file: Optional[ZApiFile] = None

class ZApiContent(BaseModel):
    type: str
    text: Optional[str] = None
    details: ZApiDetails

class ZApiWebhookPayload(BaseModel):
    instanceId: Optional[str] = None
    messageId: Optional[str] = None
    eventType: str
    content: ZApiContent

    @model_validator(mode="before")
    @classmethod
    def normalize_native_zapi(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        if "eventType" in data and "content" in data:
            return data

        zapi_type = data.get("type")
        phone = data.get("phone") or ""

        # Ignore non-ReceivedCallback events, self-sent messages, groups, newsletters, status replies
        if (
            zapi_type != "ReceivedCallback"
            or data.get("fromMe") is True
            or data.get("isGroup") is True
            or data.get("isNewsletter") is True
            or data.get("isStatusReply") is True
        ):
            return {
                "instanceId": data.get("instanceId"),
                "messageId": data.get("messageId"),
                "eventType": zapi_type or "IGNORED",
                "content": {
                    "type": "TEXT",
                    "text": "",
                    "details": {"from": phone},
                },
            }

        content_type = "TEXT"
        text = ""
        file_obj = None

        if isinstance(data.get("text"), dict):
            content_type = "TEXT"
            text = data["text"].get("message") or ""
        elif isinstance(data.get("text"), str):
            content_type = "TEXT"
            text = data["text"]
        elif isinstance(data.get("audio"), dict):
            content_type = "AUDIO"
            file_obj = {"publicUrl": data["audio"].get("audioUrl")}
        elif isinstance(data.get("image"), dict):
            content_type = "IMAGE"
            text = data["image"].get("caption") or ""
            file_obj = {"publicUrl": data["image"].get("imageUrl")}
        elif isinstance(data.get("document"), dict):
            content_type = "DOCUMENT"
            text = data["document"].get("caption") or ""
            file_obj = {
                "publicUrl": data["document"].get("documentUrl"),
                "fileName": data["document"].get("fileName"),
            }

        details: Dict[str, Any] = {"from": phone}
        if file_obj:
            details["file"] = file_obj

        return {
            "instanceId": data.get("instanceId"),
            "messageId": data.get("messageId"),
            "eventType": "MESSAGE_RECEIVED",
            "content": {
                "type": content_type,
                "text": text,
                "details": details,
            },
        }

# CRM Webhook Schema
class CrmFile(BaseModel):
    url: Optional[str] = None
    publicUrl: Optional[str] = None
    fileName: Optional[str] = None
    name: Optional[str] = None

class CrmDetails(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    
    to: str
    sender_from: str = Field(alias="from")
    file: Optional[CrmFile] = None

class CrmContent(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    
    type: str = "TEXT"  # TEXT, AUDIO, IMAGE, DOCUMENT, PDF, etc.
    text: Optional[str] = None
    direction: Optional[str] = None  # FROM_HUB, TO_HUB
    details: Optional[CrmDetails] = None

class CrmWebhookPayload(BaseModel):
    eventType: str
    content: CrmContent


# Internal Normalized Schema
class NormalizedMessage(BaseModel):
    client_id: str
    phone: str
    text: str
    type: str  # texto, audio, imagem, documento, etc.
    message_id: Optional[str] = None
    audio_url: Optional[str] = None
    image_url: Optional[str] = None
    file_url: Optional[str] = None
    raw_payload: Dict[str, Any]

# FUP (Follow-up) Schemas
from typing import Literal

FupActionType = Literal["agendar_mensagem", "audio", "figurinha", "ligawhats", "ligacao", "nenhuma"]


class FupRequestPayload(BaseModel):
    client_id: str
    phone: str
    lead_id: Optional[str] = None
    custom_context: Optional[str] = None
    from_workflow: str = "webhook_fup"
    execution_id: Optional[str] = None

class FupAgentDecision(BaseModel):
    acao: FupActionType
    quando_executar: str  # ISO 8601 com timezone offset obrigatório (ex: 2026-09-25T15:30:00-03:00)
    conteudo: Optional[str] = None
    justificativa: Optional[str] = None



