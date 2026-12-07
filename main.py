import os
import re
import time
import random
import asyncio
import httpx
from fastapi import FastAPI, Request
from prompts import SYSTEM_PROMPT

app = FastAPI()

# --- VARIABLES D'ENVIRONNEMENT (À mettre dans Render) ---
WAHA_URL = os.getenv("WAHA_URL", "").rstrip("/")
WAHA_API_KEY = os.getenv("WAHA_API_KEY", "")
WAHA_SESSION = os.getenv("WAHA_SESSION", "default")
AI_PROVIDER = os.getenv("AI_PROVIDER", "groq").lower()  # "groq" ou "gemini"
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")

# Mémoire en RAM (cibles actives + historique des 20 derniers messages)
CIBLES = {}        # { "22507...@c.us": "instructions..." }
HISTORIQUE = {}    # { "22507...@c.us": [{"role": "user", "content": "..."}] }
DERNIER_MSG = {}   # Anti-spam si elle envoie 3 messages d'un coup


def normaliser_numero(num_brut: str) -> str:
    """Convertit '+225 07 00 00 00 00' ou '0700000000' en '2250700000000@c.us'."""
    chiffres = re.sub(r"\D", "", num_brut)
    if len(chiffres) == 10 and chiffres.startswith("0"):
        chiffres = "225" + chiffres
    return f"{chiffres}@c.us"


async def waha_post(endpoint: str, payload: dict):
    headers = {"Content-Type": "application/json"}
    if WAHA_API_KEY:
        headers["X-Api-Key"] = WAHA_API_KEY
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            await client.post(f"{WAHA_URL}/api/{endpoint}", json=payload, headers=headers)
        except Exception as e:
            print(f"[Erreur WAHA {endpoint}]: {e}")


async def generer_reponse_ia(chat_id: str) -> str:
    consignes = CIBLES.get(chat_id, "Sois naturel, taquin et intéressé.")
    system_msg = SYSTEM_PROMPT.format(consignes=consignes)
    messages = HISTORIQUE.get(chat_id, [])[-20:]

    async with httpx.AsyncClient(timeout=25.0) as client:
        if AI_PROVIDER == "gemini" and GEMINI_API_KEY:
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
            return data["candidates"][0]["content"]["parts"][0]["text"]

        else:  # Groq par défaut (llama-3.3-70b-versatile = top pour le naturel)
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
            return data["choices"][0]["message"]["content"]


async def repondre_comme_humain(chat_id: str, timestamp_courant: float):
    # 1. Attend 4 sec au cas où elle écrit plusieurs messages à la suite
    await asyncio.sleep(4.0)
    if DERNIER_MSG.get(chat_id) != timestamp_courant:
        return  # Un message plus récent est arrivé, on laisse la dernière tâche répondre

    # 2. Délai réaliste avant de "voir" le message (5 à 12 secondes)
    await asyncio.sleep(random.uniform(5.0, 12.0))
    await waha_post("sendSeen", {"session": WAHA_SESSION, "chatId": chat_id})

    # 3. Génération de la réponse IA
    try:
        reponse_brute = await generer_reponse_ia(chat_id)
    except Exception as e:
        print(f"[Erreur IA]: {e}")
        return

    morceaux = [m.strip() for m in reponse_brute.split("|||") if m.strip()]
    if not morceaux:
        return

    # 4. Envoi en rafale avec simulation de frappe ("en train d'écrire...")
    for msg in morceaux:
        await waha_post("startTyping", {"session": WAHA_SESSION, "chatId": chat_id})
        temps_frappe = min(max(len(msg) * 0.08, 1.5), 5.0)
        await asyncio.sleep(temps_frappe)
        await waha_post("stopTyping", {"session": WAHA_SESSION, "chatId": chat_id})
        await waha_post("sendText", {"session": WAHA_SESSION, "chatId": chat_id, "text": msg})
        await asyncio.sleep(random.uniform(0.8, 1.8))

    # 5. Sauvegarde dans l'historique
    HISTORIQUE.setdefault(chat_id, []).append({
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
    chat_id = payload.get("from", "")
    from_me = payload.get("fromMe", False)
    body = (payload.get("body") or "").strip()

    # Ignorer les groupes et messages vides
    if not body or chat_id.endswith("@g.us"):
        return {"ok": True}

    # Cas 1 : C'est toi qui envoies une commande (/cible, /stop, /liste)
    if from_me and body.startswith(("/cible ", "/stop ", "/liste")):
        asyncio.create_task(gerer_commande(chat_id, body))
        return {"ok": True}

    # Cas 2 : Tu écris manuellement à une cible -> le bot mémorise ce que tu as dit
    if from_me and chat_id in CIBLES:
        HISTORIQUE.setdefault(chat_id, []).append({"role": "assistant", "content": body})
        return {"ok": True}

    # Cas 3 : Message reçu d'une cible active -> le bot répond
    if not from_me and chat_id in CIBLES:
        HISTORIQUE.setdefault(chat_id, []).append({"role": "user", "content": body})
        now = time.time()
        DERNIER_MSG[chat_id] = now
        asyncio.create_task(repondre_comme_humain(chat_id, now))

    return {"ok": True}
