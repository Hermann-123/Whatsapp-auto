import os
import re
import time
import random
import asyncio
import httpx
from fastapi import FastAPI, Request
from prompts import SYSTEM_PROMPT

app = FastAPI()

# --- VARIABLES D'ENVIRONNEMENT (Render) ---
WAHA_URL = os.getenv("WAHA_URL", "").rstrip("/")
WAHA_API_KEY = os.getenv("WAHA_API_KEY", "")
WAHA_SESSION = os.getenv("WAHA_SESSION", "default")
AI_PROVIDER = os.getenv("AI_PROVIDER", "gemini").lower()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")

# Mémoire en RAM
CIBLES = {}        # { "22507...@c.us" ou "...@lid": "instructions..." }
HISTORIQUE = {}    # { "id": [{"role": "user", "content": "..."}] }
DERNIER_MSG = {}   # Anti-spam si plusieurs messages arrivent d'un coup
LID_CACHE = {}     # Cache { "2463728...@lid": "22505...@c.us" }


def normaliser_numero(num_brut: str) -> str:
    """Convertit un numéro en '22507...@c.us' ou garde '... @lid' tel quel."""
    texte = num_brut.strip()
    if texte.endswith("@lid") or texte.endswith("@c.us"):
        return texte
    chiffres = re.sub(r"\D", "", texte)
    if len(chiffres) == 10 and chiffres.startswith("0"):
        chiffres = "225" + chiffres
    return f"{chiffres}@c.us"


async def lier_lid_depuis_numero(cible_id: str):
    """Demande à WAHA si ce numéro possède un code secret @lid associé."""
    if not cible_id.endswith("@c.us") or not WAHA_URL:
        return
    headers = {"X-Api-Key": WAHA_API_KEY} if WAHA_API_KEY else {}
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            res = await client.get(
                f"{WAHA_URL}/api/{WAHA_SESSION}/lids/pn/{cible_id}",
                headers=headers,
            )
            if res.status_code == 200:
                lid = res.json().get("lid", "")
                if lid:
                    LID_CACHE[lid] = cible_id
                    print(f"🔗 LID associé automatiquement : {lid} -> {cible_id}")
        except Exception as e:
            print(f"[Info LID/PN]: {e}")


async def resoudre_chat_id(raw_id: str, payload: dict) -> str:
    """Traduit un identifiant masqué @lid en vrai numéro '225...@c.us'."""
    if not raw_id:
        return ""
    if raw_id in CIBLES:
        return raw_id
    if raw_id.endswith("@c.us"):
        return raw_id
    if raw_id.endswith("@s.whatsapp.net"):
        return raw_id.replace("@s.whatsapp.net", "@c.us")
    if raw_id in LID_CACHE:
        return LID_CACHE[raw_id]

    # 1. Chercher dans les données brutes du message
    data_obj = payload.get("_data", {})
    data_key = data_obj.get("key", {})
    for val in (
        data_key.get("remoteJidAlt", ""),
        data_key.get("participantAlt", ""),
        data_key.get("senderPn", ""),
        data_obj.get("senderPn", ""),
    ):
        if val and ("@s.whatsapp.net" in val or "@c.us" in val):
            pn = normaliser_numero(val.split("@")[0])
            LID_CACHE[raw_id] = pn
            return pn

    # 2. Demander à WAHA via /lids et /contacts
    if raw_id.endswith("@lid") and WAHA_URL:
        headers = {"X-Api-Key": WAHA_API_KEY} if WAHA_API_KEY else {}
        async with httpx.AsyncClient(timeout=10.0) as client:
            for url in (
                f"{WAHA_URL}/api/{WAHA_SESSION}/lids/{raw_id}",
                f"{WAHA_URL}/api/contacts?contactId={raw_id}&session={WAHA_SESSION}",
            ):
                try:
                    res = await client.get(url, headers=headers)
                    if res.status_code == 200:
                        info = res.json()
                        pn_brut = (
                            info.get("pn")
                            or info.get("phoneNumber")
                            or info.get("number")
                            or ""
                        )
                        if pn_brut:
                            pn = normaliser_numero(pn_brut)
                            LID_CACHE[raw_id] = pn
                            return pn
                except Exception as e:
                    print(f"[Erreur résolution LID {raw_id}]: {e}")

    return raw_id


async def waha_post(endpoint: str, payload: dict):
    headers = {"Content-Type": "application/json"}
    if WAHA_API_KEY:
        headers["X-Api-Key"] = WAHA_API_KEY
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            res = await client.post(f"{WAHA_URL}/api/{endpoint}", json=payload, headers=headers)
            if res.status_code >= 400:
                print(f"[Erreur WAHA {endpoint} {res.status_code}]: {res.text}")
        except Exception as e:
            print(f"[Erreur WAHA {endpoint}]: {e}")


async def generer_reponse_ia(cible_id: str) -> str:
    consignes = CIBLES.get(cible_id, "Sois naturel, taquin et intéressé.")
    system_msg = SYSTEM_PROMPT.format(consignes=consignes)
    messages = HISTORIQUE.get(cible_id, [])[-20:]

    async with httpx.AsyncClient(timeout=25.0) as client:
        if (AI_PROVIDER == "gemini" or not GROQ_API_KEY) and GEMINI_API_KEY:
            contents = [
                {
                    "role": "model" if m["role"] == "assistant" else "user",
                    "parts": [{"text": m["content"]}]
                }
                for m in messages
            ]
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
            body = {
                "system_instruction": {"parts": [{"text": system_msg}]},
                "contents": contents,
                "generationConfig": {"temperature": 0.85, "maxOutputTokens": 250}
            }
            res = await client.post(url, json=body)
            data = res.json()
            if "candidates" not in data:
                print(f"[Erreur Gemini]: {data}")
                return ""
            return data["candidates"][0]["content"]["parts"][0]["text"]

        else:
            url = "https://api.groq.com/openai/v1/chat/completions"
            headers = {"Authorization": f"Bearer {GROQ_API_KEY}"}
            body = {
                "model": "llama-3.3-70b-versatile",
                "messages": [{"role": "system", "content": system_msg}] + messages,
                "temperature": 0.85,
                "max_tokens": 250
            }
            res = await client.post(url, json=body, headers=headers)
            data = res.json()
            if "choices" not in data:
                print(f"[Erreur Groq]: {data}")
                return ""
            return data["choices"][0]["message"]["content"]


async def repondre_comme_humain(cible_id: str, raw_chat_id: str, timestamp_courant: float):
    await asyncio.sleep(4.0)
    if DERNIER_MSG.get(cible_id) != timestamp_courant:
        return

    await asyncio.sleep(random.uniform(4.0, 8.0))
    await waha_post("sendSeen", {"session": WAHA_SESSION, "chatId": raw_chat_id})

    try:
        reponse_brute = await generer_reponse_ia(cible_id)
    except Exception as e:
        print(f"[Erreur IA]: {e}")
        return

    morceaux = [m.strip() for m in reponse_brute.split("|||") if m.strip()]
    if not morceaux:
        return

    for msg in morceaux:
        await waha_post("startTyping", {"session": WAHA_SESSION, "chatId": raw_chat_id})
        temps_frappe = min(max(len(msg) * 0.08, 1.5), 5.0)
        await asyncio.sleep(temps_frappe)
        await waha_post("stopTyping", {"session": WAHA_SESSION, "chatId": raw_chat_id})
        await waha_post("sendText", {"session": WAHA_SESSION, "chatId": raw_chat_id, "text": msg})
        await asyncio.sleep(random.uniform(0.8, 1.8))

    print(f"🤖 Réponse envoyée à {cible_id} ({len(morceaux)} message(s))")

    HISTORIQUE.setdefault(cible_id, []).append({
        "role": "assistant",
        "content": " ".join(morceaux)
    })


async def gerer_commande(chat_id_admin: str, texte: str):
    """Gère tes commandes secrètes envoyées dans 'Message à soi-même'."""
    if texte.startswith("/cible "):
        contenu = texte[7:].strip()
        if "|" in contenu:
            num_part, instr_part = contenu.split("|", 1)
        else:
            num_part, instr_part = contenu, "Sois drôle, charmant et naturel."
        cible_id = normaliser_numero(num_part)
        CIBLES[cible_id] = instr_part.strip()
        HISTORIQUE.setdefault(cible_id, [])
        await lier_lid_depuis_numero(cible_id)
        reponse = f"✅ Cible activée : {cible_id}\n📝 Consignes : {CIBLES[cible_id]}"

    elif texte.startswith("/stop "):
        cible_id = normaliser_numero(texte[6:].strip())
        if cible_id in CIBLES:
            del CIBLES[cible_id]
            reponse = f"🛑 Bot désactivé pour {cible_id}. Tu as repris la main."
        else:
            reponse = f"⚠️ Aucune cible active pour {cible_id}."

    elif texte.startswith("/liste"):
        if not CIBLES:
            reponse = "📭 Aucune cible active pour le moment."
        else:
            lignes = [f"• {k} : {v}" for k, v in CIBLES.items()]
            reponse = "🎯 Cibles actives :\n" + "\n".join(lignes)
    else:
        return

    await waha_post("sendText", {"session": WAHA_SESSION, "chatId": chat_id_admin, "text": reponse})


@app.get("/")
async def health_check():
    return {"status": "online", "cibles_actives": len(CIBLES)}


@app.post("/webhook")
async def waha_webhook(request: Request):
    data = await request.json()
    if data.get("event") not in ("message", "message.any"):
        return {"ok": True}

    payload = data.get("payload", {})
    raw_from = payload.get("from", "")
    raw_to = payload.get("to", "")
    from_me = payload.get("fromMe", False)
    body = (payload.get("body") or "").strip()

    if not body or "status@broadcast" in raw_from or raw_from.endswith("@g.us"):
        return {"ok": True}

    if from_me and body.startswith(("/cible ", "/stop ", "/liste")):
        asyncio.create_task(gerer_commande(raw_from, body))
        return {"ok": True}

    if from_me:
        destinataire_raw = raw_to or raw_from
        cible_id = await resoudre_chat_id(destinataire_raw, payload)
        if cible_id in CIBLES:
            HISTORIQUE.setdefault(cible_id, []).append({"role": "assistant", "content": body})
        return {"ok": True}

    cible_id = await resoudre_chat_id(raw_from, payload)
    actif = (cible_id in CIBLES) or (raw_from in CIBLES)
    cible_finale = cible_id if cible_id in CIBLES else raw_from
    print(f"📩 Message reçu de {raw_from} -> résolu en {cible_id} | Actif : {actif}")

    if actif:
        HISTORIQUE.setdefault(cible_finale, []).append({"role": "user", "content": body})
        now = time.time()
        DERNIER_MSG[cible_finale] = now
        asyncio.create_task(repondre_comme_humain(cible_finale, raw_from, now))

    return {"ok": True}
