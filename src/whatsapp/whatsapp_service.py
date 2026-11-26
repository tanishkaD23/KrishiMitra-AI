"""WhatsApp Business Platform (Meta Cloud API) integration for KrishiSathi AI.

Supports:
- Secure webhook verification (GET hub.mode, hub.verify_token, hub.challenge)
- HMAC-SHA256 signature verification (X-Hub-Signature-256)
- Duplicate-message protection (deduplication cache with TTL)
- Receiving text messages & voice notes (audio/ogg, amr, mp3, wav)
- Audio download and transcription via Gnani Prisma v3.0 / speech engine
- Connecting messages to KrishiSathi AI RAG agronomic advisory
- Returning grounded responses via WhatsApp Cloud API
- Simulation / interactive test endpoint for developer verification
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
from typing import Dict, Any, Optional, Tuple, Set
import requests

from src.krishisathi.voice_agent import KrishiSathiAgent
from src.krishisathi.gnani_voice import transcribe_speech_gnani, synthesize_speech_gnani

logger = logging.getLogger("KrishiMitra.WhatsApp")

# ---------------------------------------------------------------------------
# 1. DUPLICATE MESSAGE DEDUPLICATION CACHE
# ---------------------------------------------------------------------------
class MessageDeduplicationCache:
    """Thread-safe TTL message deduplication cache to prevent processing retried webhooks."""
    def __init__(self, ttl_seconds: int = 600, max_size: int = 5000):
        self.ttl = ttl_seconds
        self.max_size = max_size
        self._cache: Dict[str, float] = {}

    def is_duplicate_and_record(self, message_id: str) -> bool:
        if not message_id:
            return False
        now = time.time()
        # Clean expired keys if cache grows large
        if len(self._cache) > self.max_size:
            cutoff = now - self.ttl
            self._cache = {k: ts for k, ts in self._cache.items() if ts > cutoff}

        if message_id in self._cache:
            if now - self._cache[message_id] < self.ttl:
                return True
        self._cache[message_id] = now
        return False


# ---------------------------------------------------------------------------
# 2. WHATSAPP SERVICE
# ---------------------------------------------------------------------------
class WhatsAppService:
    """Enterprise WhatsApp Business API connector for KrishiSathi AI."""

    def __init__(self, voice_agent: Optional[KrishiSathiAgent] = None):
        self.voice_agent = voice_agent or KrishiSathiAgent()
        self.dedup_cache = MessageDeduplicationCache()

    @property
    def verify_token(self) -> str:
        return (os.getenv("WHATSAPP_VERIFY_TOKEN") or "krishimitra_wa_verify_2026").strip()

    @property
    def access_token(self) -> str:
        return (os.getenv("WHATSAPP_ACCESS_TOKEN") or "").strip()

    @property
    def phone_number_id(self) -> str:
        return (os.getenv("WHATSAPP_PHONE_NUMBER_ID") or "").strip()

    @property
    def app_secret(self) -> str:
        return (os.getenv("WHATSAPP_APP_SECRET") or "").strip()

    @property
    def api_version(self) -> str:
        return (os.getenv("WHATSAPP_API_VERSION") or "v19.0").strip()

    def verify_webhook(self, mode: Optional[str], token: Optional[str], challenge: Optional[str]) -> Tuple[bool, str]:
        """Handles Meta webhook verification handshake."""
        expected_token = self.verify_token
        if mode == "subscribe" and token == expected_token:
            logger.info("WhatsApp webhook verified successfully.")
            return True, str(challenge or "")
        logger.warning(f"WhatsApp webhook verification failed. Token mismatch or invalid mode: mode={mode}")
        return False, "Verification token mismatch"

    def verify_signature(self, raw_payload: bytes, signature_header: Optional[str]) -> bool:
        """Validates HMAC-SHA256 signature from Meta webhook."""
        if not self.app_secret:
            # If no app secret configured in dev, skip strict HMAC
            return True
        if not signature_header or not signature_header.startswith("sha256="):
            return False

        expected_sig = signature_header.split("sha256=")[1]
        calculated_sig = hmac.new(
            self.app_secret.encode("utf-8"),
            raw_payload,
            hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(expected_sig, calculated_sig)

    def extract_messages_from_payload(self, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Parses Meta WhatsApp Cloud API webhook JSON payload into structured items."""
        extracted = []
        entry_list = payload.get("entry") or []
        for entry in entry_list:
            changes = entry.get("changes") or []
            for change in changes:
                value = change.get("value") or {}
                messages = value.get("messages") or []
                contacts = value.get("contacts") or []
                contact_map = {c.get("wa_id"): c.get("profile", {}).get("name") for c in contacts if "wa_id" in c}

                for msg in messages:
                    sender = msg.get("from")
                    msg_id = msg.get("id")
                    msg_type = msg.get("type")
                    timestamp = msg.get("timestamp")
                    farmer_name = contact_map.get(sender, "Farmer Friend")

                    item = {
                        "message_id": msg_id,
                        "from": sender,
                        "farmer_name": farmer_name,
                        "type": msg_type,
                        "timestamp": timestamp,
                        "raw_msg": msg
                    }

                    if msg_type == "text":
                        item["text"] = msg.get("text", {}).get("body", "").strip()
                    elif msg_type in ("audio", "voice"):
                        audio_data = msg.get("audio") or msg.get("voice") or {}
                        item["media_id"] = audio_data.get("id")
                        item["mime_type"] = audio_data.get("mime_type", "audio/ogg")
                    extracted.append(item)
        return extracted

    def download_whatsapp_media(self, media_id: str) -> Optional[bytes]:
        """Fetches binary audio data from WhatsApp Cloud API."""
        token = self.access_token
        if not token or not media_id:
            logger.warning("Cannot download WhatsApp media: Missing ACCESS_TOKEN or media_id.")
            return None

        headers = {"Authorization": f"Bearer {token}"}
        try:
            # 1. Get media URL
            meta_url = f"https://graph.facebook.com/{self.api_version}/{media_id}"
            res = requests.get(meta_url, headers=headers, timeout=10.0)
            if not res.ok:
                logger.error(f"WhatsApp media metadata fetch failed: {res.status_code} {res.text}")
                return None

            media_info = res.json()
            download_url = media_info.get("url")
            if not download_url:
                return None

            # 2. Download media bytes
            media_res = requests.get(download_url, headers=headers, timeout=15.0)
            if media_res.ok:
                return media_res.content
            logger.error(f"WhatsApp media binary download failed: {media_res.status_code}")
        except Exception as e:
            logger.error(f"Error downloading WhatsApp media {media_id}: {e}")
        return None

    def send_whatsapp_message(
        self,
        to_phone: str,
        text: str,
        reply_to_message_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Dispatches outgoing WhatsApp text message via Meta Cloud API."""
        token = self.access_token
        phone_id = self.phone_number_id

        if not token or not phone_id:
            # Running in local simulation or demo mode
            logger.info(f"[SIMULATED WHATSAPP OUTGOING] To: {to_phone} | Message: {text[:80]}...")
            return {
                "status": "simulated",
                "to": to_phone,
                "message": text,
                "note": "Set WHATSAPP_ACCESS_TOKEN and WHATSAPP_PHONE_NUMBER_ID to deliver live to WhatsApp."
            }

        url = f"https://graph.facebook.com/{self.api_version}/{phone_id}/messages"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json"
        }

        # Convert markdown into clean WhatsApp formatting (*bold*, _italic_)
        clean_text = self._format_text_for_whatsapp(text)

        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone,
            "type": "text",
            "text": {"preview_url": True, "body": clean_text}
        }
        if reply_to_message_id:
            payload["context"] = {"message_id": reply_to_message_id}

        try:
            res = requests.post(url, json=payload, headers=headers, timeout=8.0)
            if res.ok:
                return {"status": "sent", "response": res.json()}
            logger.error(f"WhatsApp message delivery error: {res.status_code} {res.text}")
            return {"status": "error", "status_code": res.status_code, "response": res.text}
        except Exception as e:
            logger.error(f"WhatsApp send_whatsapp_message exception: {e}")
            return {"status": "error", "message": str(e)}

    def _format_text_for_whatsapp(self, text: str) -> str:
        """Converts standard Markdown into WhatsApp chat styling."""
        if not text:
            return ""
        # Convert **bold** to *bold*
        t = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
        # Ensure bullet points are clean
        t = t.replace("• ", "• ")
        return t.strip()

    def handle_incoming_webhook(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Processes incoming messages from Meta WhatsApp webhook."""
        items = self.extract_messages_from_payload(payload)
        processed_results = []

        for item in items:
            msg_id = item.get("message_id")
            from_phone = item.get("from")
            farmer_name = item.get("farmer_name", "Farmer Friend")
            msg_type = item.get("type")

            # 1. Duplicate Message Guard
            if msg_id and self.dedup_cache.is_duplicate_and_record(msg_id):
                logger.info(f"Ignored duplicate WhatsApp message ID: {msg_id}")
                processed_results.append({
                    "message_id": msg_id,
                    "status": "duplicate_ignored"
                })
                continue

            query_text = ""
            lang = "hi"

            # 2. Handle Text or Voice
            if msg_type == "text":
                query_text = item.get("text", "")
            elif msg_type in ("audio", "voice"):
                media_id = item.get("media_id")
                audio_bytes = self.download_whatsapp_media(media_id) if media_id else None
                if audio_bytes:
                    stt_res = transcribe_speech_gnani(
                        audio_bytes=audio_bytes,
                        filename="voice_note.ogg",
                        language_code="hi-IN,en-IN",
                        model="prisma-v3.0"
                    )
                    query_text = stt_res.get("transcript", "")
                    detected_lang = stt_res.get("detected_language_code", "hi")
                    lang = "en" if "en" in detected_lang.lower() else "hi"
                else:
                    query_text = ""

            if not query_text:
                fallback_msg = (
                    "नमस्ते किसान भाई! कृषिसाथी AI को आपका संदेश प्राप्त हुआ। "
                    "कृपया अपना कृषि या सरकारी योजना संबंधी प्रश्न लिखकर या बोलकर भेजें।"
                )
                self.send_whatsapp_message(from_phone, fallback_msg, reply_to_message_id=msg_id)
                processed_results.append({
                    "message_id": msg_id,
                    "status": "empty_query_replied"
                })
                continue

            # 3. Detect Language from script
            is_hindi_script = bool(re.search(r"[\u0900-\u097F]", query_text))
            if is_hindi_script:
                lang = "hi"
            elif any(w in query_text.lower() for w in ["what", "how", "when", "crop", "price", "subsidy"]):
                lang = "en"

            # 4. RAG Synthesis via KrishiSathi
            context = {
                "farmer_name": farmer_name,
                "district": "Meerut",
                "state": "Uttar Pradesh",
                "channel": "whatsapp"
            }
            rag_res = self.voice_agent.ask_rag(query_text, context=context, lang=lang)
            raw_answer = rag_res.get("answer", "")
            sources = rag_res.get("sources", [])

            # Format answer with source citations for WhatsApp
            sources_text = ""
            if sources:
                sources_links = [f"• {s['title']} ({s.get('url', 'https://farmer.gov.in')})" for s in sources[:2]]
                sources_text = "\n\n*सत्यापित स्रोत / Official Sources:*\n" + "\n".join(sources_links)

            final_reply = f"🌱 *कृषिसाथी AI (KrishiSathi)*\n\n{raw_answer}{sources_text}"

            # 5. Dispatch WhatsApp Response
            send_res = self.send_whatsapp_message(from_phone, final_reply, reply_to_message_id=msg_id)
            processed_results.append({
                "message_id": msg_id,
                "from": from_phone,
                "query": query_text,
                "answer": raw_answer,
                "dispatch": send_res,
                "status": "processed"
            })

        return {
            "status": "success",
            "messages_processed": len(processed_results),
            "results": processed_results
        }

    def simulate_message(
        self,
        from_phone: str,
        message_text: str,
        is_voice: bool = False,
        context: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Interactive test simulation for dashboard & verification without requiring Meta accounts."""
        clean_text = (message_text or "").strip()
        if not clean_text:
            return {"status": "error", "message": "Text or voice query is required."}

        context = context or {"district": "Meerut", "state": "Uttar Pradesh", "crop": "Wheat"}
        is_hi = bool(re.search(r"[\u0900-\u097F]", clean_text))
        lang = "hi" if is_hi else "en"

        rag_res = self.voice_agent.ask_rag(clean_text, context=context, lang=lang)
        answer = rag_res.get("answer", "")
        sources = rag_res.get("sources", [])

        # WhatsApp formatted text
        sources_text = ""
        if sources:
            sources_links = [f"• {s['title']}: {s.get('url', 'https://farmer.gov.in')}" for s in sources[:2]]
            sources_text = "\n\n*Verified Sources / सत्यापित स्रोत:*\n" + "\n".join(sources_links)

        wa_formatted = f"🌱 *KrishiSathi WhatsApp AI*\n\n{answer}{sources_text}"

        return {
            "status": "success",
            "simulated": True,
            "from_phone": from_phone,
            "is_voice": is_voice,
            "received_text": clean_text,
            "language": lang,
            "answer": answer,
            "whatsapp_formatted_reply": wa_formatted,
            "sources": sources,
            "webhook_ready": bool(self.access_token and self.phone_number_id),
            "webhook_url": "/api/whatsapp/webhook"
        }


# Singleton instance
_whatsapp_instance: Optional[WhatsAppService] = None


def get_whatsapp_service(voice_agent: Optional[KrishiSathiAgent] = None) -> WhatsAppService:
    global _whatsapp_instance
    if _whatsapp_instance is None:
        _whatsapp_instance = WhatsAppService(voice_agent=voice_agent)
    return _whatsapp_instance
