import os
import re
import json
import time
import random
import asyncio
import httpx
from fastapi import FastAPI, Request

try:
    from prompts import SYSTEM_PROMPT
except Exception:
    SYSTEM_PROMPT = (
        "Tu es l'utilisateur lui-même sur WhatsApp en Côte d'Ivoire. "
        "Réponds en français ivoirien naturel, court, fluide et humain, jamais comme un robot. "
        "Sépare tes bulles de messages par ||| si tu envoies plusieurs petits messages.\n"
        "Consignes : {consignes}"
    )

app = FastAPI()

# --- VARIABLES D'ENVIRONNEMENT (Render) ---
WAHA_URL = os.getenv("WAHA_URL", "").rstrip("/")
WAHA_API_KEY = os.getenv("WAHA_API_KEY", "")
WAHA_SESSION = os.getenv("WAHA_SESSION", "default")
AI_PROVIDER = os.getenv("AI_PROVIDER", "gemini").lower()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
CIBLES_DEFAULT = os.getenv("CIBLES_DEFAULT", "")

FICHIER_MEMOIRE = "bot_memory.json"

MOTS_IGNORES = {
    "cest", "est", "mon", "ton", "son", "une", "des", "les", "pour", "avec",
    "dans", "sur", "pas", "que", "qui", "quoi", "elle", "lui", "cause", "parle",
    "francais", "français", "ivoirien", "naturel", "naturellement", "ami",
    "amie", "pote", "gars", "meilleur", "meilleure", "proche", "souvent",
    "comme", "tres", "très", "bien", "cool", "drole", "drôle", "taquin",
    "appelle", "appel", "sois", "reste", "bref", "petit", "petite", "samuser"
}


def normaliser_numero(num_brut: str) -> str:
    texte = num_brut.strip()
    if texte.endswith("@lid") or texte.endswith("@c.us"):
        return texte
    chiffres = re.sub(r"\D", "", texte)
    if len(chiffres) == 10 and chiffres.startswith("0"):
        chiffres = "225" + chiffres
    return f"{chiffres}@c.us"


def charger_memoire():
    cibles = {}
    lid_map = {}

    # 1. Charger les cibles permanentes définies dans Render (CIBLES_DEFAULT)
    if CIBLES_DEFAULT.strip():
        for bloc in CIBLES_DEFAULT.split(";;"):
            bloc = bloc.strip()
            if not bloc:
                continue
            if "|" in bloc:
                num_p, instr_p = bloc.split("|", 1)
            else:
                num_p, instr_p = bloc, "Cause en français ivoirien naturel."
            cibles[normaliser_numero(num_p)] = instr_p.strip()

    # 2. Charger la mémoire locale si présente
    if os.path.exists(FICHIER_MEMOIRE):
        try:
            with open(FICHIER_MEMOIRE, "r", encoding="utf-8") as f:
                data = json.load(f)
                cibles.update(data.get("cibles", {}))
                lid_map.update(data.get("lid_map", {}))
        except Exception:
            pass

    return cibles, lid_map


def sauvegarder_memoire():
    try:
        with open(FICHIER_MEMOIRE, "w", encoding="utf-8") as f:
            json.dump({"cibles": CIBLES, "lid_map": LID_MAP}, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[Erreur sauvegarde]: {e}")


CIBLES, LID_MAP = charger_memoire()
HISTORIQUE = {}
DERNIER_MSG = {}
DERNIERS_CONTACTS = {}


def extraire_nom_whatsapp(payload: dict) -> str:
    data_obj = payload.get("_data", {})
    info_obj = data_obj.get("Info", {}) if isinstance(data_obj.get("Info"), dict) else {}
    for candidat in (
        payload.get("notifyName"),
        payload.get("pushName"),
        data_obj.get("notifyName"),
        data_obj.get("pushName"),
        info_obj.get("PushName"),
    ):
        if candidat and isinstance(candidat, str):
            return candidat.strip()
    return ""


def nettoyer_mots(texte: str) -> set:
    mots = re.findall(r"[a-zA-ZÀ-ÿ]{3,}", texte.lower())
    return {m for m in mots if m not in MOTS_IGNORES}


def trouver_cible(raw_from: str, payload: dict) -> str:
    """Associe automatiquement un expéditeur (@lid ou @c.us) à une cible active."""
    if not raw_from:
        return ""

    # 1. Correspondance directe
    if raw_from in CIBLES:
        return raw_from

    # 2. Déjà mémorisé dans le dictionnaire @lid -> cible
    if raw_from in LID_MAP and LID_MAP[raw_from] in CIBLES:
        return LID_MAP[raw_from]

    # 3. Fouille tout le message brut pour trouver le numéro caché
    contenu_brut = json.dumps(payload, ensure_ascii=False)
    for cid in CIBLES:
        if cid.endswith("@c.us"):
            num_13 = cid.replace("@c.us", "")
            num_10 = num_13[3:] if (num_13.startswith("225") and len(num_13) == 13) else num_13
            if num_13 in contenu_brut or num_10 in contenu_brut:
                LID_MAP[raw_from] = cid
                sauvegarder_memoire()
                print(f"🔗 Numéro retrouvé dans le message : {raw_from} -> {cid}")
                return cid

    # 4. Reconnaissance automatique par le prénom WhatsApp (ex: Mocta)
    nom_wa = extraire_nom_whatsapp(payload)
    mots_nom = nettoyer_mots(nom_wa)
    if mots_nom:
        for cid, instr in CIBLES.items():
            mots_instr = nettoyer_mots(instr)
            if mots_nom & mots_instr:
                LID_MAP[raw_from] = cid
                sauvegarder_memoire()
                print(f"🔗 Contact reconnu par son prénom ({nom_wa}) : {raw_from} -> {cid}")
                return cid

    return ""


async def waha_post(endpoint: str, payload: dict):
    headers = {"Content-Type": "application/json"}
    if WAHA_API_KEY:
        headers["X-Api-Key"] = WAHA_API_KEY
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            res = await client.post(f"{WAHA_URL}/api/{endpoint}", json=payload, headers=headers)
            if res.status_code >= 400:
                print(f"[Alerte WAHA {endpoint} {res.status_code}]: {res.text}")
        except Exception as e:
            print(f"[Erreur WAHA {endpoint}]: {e}")


async def generer_reponse_ia(cible_id: str) -> str:
    consignes = CIBLES.get(cible_id, "Sois naturel, taquin et intéressé.")
    if "{consignes}" in SYSTEM_PROMPT:
        system_msg = SYSTEM_PROMPT.replace("{consignes}", consignes)
    else:
        system_msg = f"{SYSTEM_PROMPT}\n\nConsignes : {consignes}"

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
                "generationConfig": {"temperature": 0.85, "maxOutputTokens": 1000}
            }
            res = await client.post(url, json=body)
            data = res.json()
            candidates = data.get("candidates", [])
            if not candidates:
                print(f"[Erreur Gemini]: {data}")
                return ""
            parts = candidates[0].get("content", {}).get("parts", [])
            return "\n".join(p.get("text", "") for p in parts if "text" in p).strip()

        else:
            url = "https://api.groq.com/openai/v1/chat/completions"
            headers = {"Authorization": f"Bearer {GROQ_API_KEY}"}
            body = {
                "model": "llama-3.3-70b-versatile",
                "messages": [{"role": "system", "content": system_msg}] + messages,
                "temperature": 0.85,
                "max_tokens": 300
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

    await asyncio.sleep(random.uniform(3.0, 6.0))
    await waha_post("sendSeen", {"session": WAHA_SESSION, "chatId": raw_chat_id})

    try:
        reponse_brute = await generer_reponse_ia(cible_id)
    except Exception as e:
        print(f"[Erreur IA]: {e}")
        return

    morceaux = [m.strip() for m in reponse_brute.split("|||") if m.strip()]
    if not morceaux:
        print(f"[IA vide] Rien généré pour {cible_id}")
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
    if texte.startswith("/cible "):
        contenu = texte[7:].strip()
        if "|" in contenu:
            num_part, instr_part = contenu.split("|", 1)
        else:
            num_part, instr_part = contenu, "Sois drôle, charmant et naturel."
        cible_id = normaliser_numero(num_part)
        CIBLES[cible_id] = instr_part.strip()
        sauvegarder_memoire()
        HISTORIQUE.setdefault(cible_id, [])
        reponse = f"✅ Cible activée : {cible_id}\n📝 Consignes : {CIBLES[cible_id]}"

    elif texte.startswith("/stop "):
        cible_id = normaliser_numero(texte[6:].strip())
        if cible_id in CIBLES:
            del CIBLES[cible_id]
            sauvegarder_memoire()
            reponse = f"🛑 Bot désactivé pour {cible_id}. Tu as repris la main."
        else:
            reponse = f"⚠️ Aucune cible active pour {cible_id}."

    elif texte.startswith("/liste"):
        if not CIBLES:
            reponse = "📭 Aucune cible active pour le moment."
        else:
            lignes = [f"• {k} : {v}" for k, v in CIBLES.items()]
            reponse = "🎯 Cibles actives :\n" + "\n".join(lignes)

    elif texte.startswith("/derniers"):
        if not DERNIERS_CONTACTS:
            reponse = "📭 Aucun message reçu depuis le démarrage."
        else:
            lignes = [
                f"• {cid} ({info['nom'] or 'Inconnu'}) : « {info['msg']} »"
                for cid, info in list(DERNIERS_CONTACTS.items())[-5:]
            ]
            reponse = "📋 Derniers contacts reçus :\n" + "\n".join(lignes) + "\n\nEnvoie :\n/cible ID | ta consigne"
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

    # Commandes envoyées dans "Vous"
    if from_me and body.startswith(("/cible ", "/stop ", "/liste", "/derniers")):
        asyncio.create_task(gerer_commande(raw_from, body))
        return {"ok": True}

    # Messages manuels envoyés par toi à une cible
    if from_me:
        dest = raw_to or raw_from
        cible_dest = LID_MAP.get(dest, dest)
        if cible_dest in CIBLES:
            HISTORIQUE.setdefault(cible_dest, []).append({"role": "assistant", "content": body})
        return {"ok": True}

    # Mémoriser les derniers expéditeurs pour /derniers
    nom_wa = extraire_nom_whatsapp(payload)
    DERNIERS_CONTACTS[raw_from] = {"nom": nom_wa, "msg": body[:40]}

    # Vérifier si l'expéditeur est une cible
    cible_id = trouver_cible(raw_from, payload)
    print(f"📩 Reçu de {raw_from} ({nom_wa}) -> Cible : {cible_id or 'NON'}")

    if cible_id:
        HISTORIQUE.setdefault(cible_id, []).append({"role": "user", "content": body})
        now = time.time()
        DERNIER_MSG[cible_id] = now
        asyncio.create_task(repondre_comme_humain(cible_id, raw_from, now))

    return {"ok": True}
