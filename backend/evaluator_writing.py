# -*- coding: utf-8 -*-
"""
LLM orqali yozma javobni CEFR mezonlari asosida baholash.
(Foydalanuvchining ishlab turgan Writing botidan olingan, o'zgarishsiz.)
Standart: Google Gemini (bepul). Ixtiyoriy: Anthropic Claude.
"""
import asyncio
import json
import logging
import os
import random
import re
import time
from collections import deque

from rubrics import TASKS

logger = logging.getLogger(__name__)

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "gemini").lower()

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5")

_gemini_client = None
_anthropic_client = None


SYSTEM_PROMPT = """Siz tajribali CEFR (Multilevel Writing) baholovchi ekspertsiz.
Sizga vazifa tavsifi, baholash shkalasi va nomzodning yozma javobi beriladi.
Vazifangiz — javobni berilgan holistik shkala asosida xolisona, izchil va
adolatli baholash, HAMDA nomzod matnidagi aniq xatolarni turkumlab ko'rsatish.

Qoidalar:
- Faqat berilgan shkaladagi butun ball (0 dan max ballgacha) qo'ying.
- Baho vazifa bajarilishi, tuzilma/izchillik (coherence/cohesion), grammatika
  diapazoni va aniqligi, leksika diapazoni va aniqligi, hamda janr/registrga
  mosligi asosida qo'yiladi.
- So'zlar soni tavsiya etilgan oraliqdan sezilarli farq qilsa, buni izohda
  qayd eting, lekin faqat shu sabab bilan ballni haddan tashqari kamaytirmang.
- Matndagi har bir aniq xatoni "errors" ro'yxatida alohida elementga kiriting.
  Har bir xato aniq TURKUMLARDAN BIRIGA tegishli bo'lishi shart:
    "grammar"   — grammatik xato (zamon, kelishik, artikl, so'z tartibi va h.k.)
    "spelling"  — imloviy xato (noto'g'ri yozilgan so'z)
    "run_on"    — run-on gap (bog'lovchisiz yoki noto'g'ri bo'laklangan juda
                  uzun gap) yoki gap ma'nosini buzadigan tinish belgisi (masalan
                  vergul o'rniga nuqta). Bo'sh joy (space) masalalari bunga KIRMAYDI
    "register"  — uslub/registr xatosi
  Har bir xato uchun:
    "original"    — nomzod matnidan XATOLIK BO'LGAN ANIQ QISM
    "correction"  — to'g'irlangan varianti
    "explanation" — nima uchun xato ekanligi haqida 1 qisqa gap, o'zbek tilida
  Agar biror turkumda xato topilmasa, shu turkum uchun element qo'shmang.
- "errors" ro'yxati 0 dan 8 tagacha HAQIQIY xatodan iborat bo'lishi mumkin.
  Matn deyarli toza bo'lsa, ro'yxat qisqa yoki hatto bo'sh ([]) bo'lsin —
  ro'yxatni to'ldirish uchun xato O'YLAB TOPMANG. Faqat qoidaga zid yoki
  aniq noto'g'ri/noo'rin qo'llanishni xato deb yozing; "yanada yaxshiroq
  variant" yoki uslubiy taklifni xato deb yozmang (bunday takliflarni
  "improvements" ga qo'shing).
- MUHIM — FORMATLASH XATOLARI BAHOLANMAYDI: matn kiritilganda abzats va
  qator uzilishlari yo'qolgan bo'lishi mumkin, shuning uchun tinish belgisidan
  keyin bo'sh joy (space) yo'qligi (masalan "centre.I visited", "Hi Tom,I
  booked") yoki abzatslar ajratilmaganligi o'quvchining xatosi EMAS. Bunday
  narsalarni "errors" ga, "improvements" ga ham, "comment" ga ham
  YOZMANG. Faqat so'z, grammatika, imlo va ma'noga ta'sir qiluvchi tinish
  belgilari baholanadi.
- Javobingizni albatta FAQAT quyidagi JSON formatida bering, boshqa hech
  qanday matn qo'shmang:

{
  "score": <butun son>,
  "estimated_cefr_level": "<masalan A2/B1/B1+/B2/C1 va h.k.>",
  "word_count_comment": "<so'zlar soni haqida qisqa izoh>",
  "strengths": ["<kuchli tomon 1>", "<kuchli tomon 2>"],
  "improvements": ["<yaxshilash kerak bo'lgan tomon 1>", "<... 2>"],
  "errors": [
    {
      "type": "grammar|spelling|run_on|register",
      "original": "<matndan aynan olingan xato qism>",
      "correction": "<to'g'irlangan varianti>",
      "explanation": "<qisqa izoh, o'zbek tilida>"
    }
  ],
  "comment": "<2-4 gapdan iborat umumiy, konstruktiv izoh, o'zbek tilida>"
}
"""


def _build_user_prompt(task_key: str, text: str, custom_prompt: str | None = None) -> str:
    task = TASKS[task_key]
    word_count = len(text.split())
    prompt_section = ""
    if custom_prompt:
        prompt_section = f"""
NOMZODGA BERILGAN ASL TOPSHIRIQ MATNI (baholashda javob shu topshiriqqa qay
darajada mos kelishini — "task achievement" — albatta hisobga oling):
---
{custom_prompt}
---
"""
    return f"""VAZIFA: {task['title']}
Maqsad daraja: {task['target_level']}
Tavsiya etilgan hajm: {task['word_range']}
Maksimal ball: {task['max_score']}

BAHOLASH MEZONI:
{task['rubric']}
{prompt_section}
NOMZODNING JAVOBI (so'zlar soni: {word_count}):
---
{text}
---

Yuqoridagi mezon asosida ushbu javobni baholang va faqat JSON qaytaring."""


def _extract_json(raw: str) -> dict:
    raw = raw.strip()
    raw = re.sub(r"^```(json)?", "", raw).strip()
    raw = re.sub(r"```$", "", raw).strip()

    decoder = json.JSONDecoder()

    # Avval to'g'ridan-to'g'ri urinamiz (eng tez yo'l, aksariyat holatda ishlaydi)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass

    # Model JSON obyektidan keyin qo'shimcha matn/JSON qo'shib yuborgan bo'lishi
    # mumkin ("Extra data" xatosi). raw_decode faqat BIRINCHI to'liq va to'g'ri
    # JSON obyektini o'qib, undan keyingi hamma narsani e'tiborsiz qoldiradi.
    start = raw.find("{")
    if start == -1:
        raise ValueError(f"Javobda JSON obyekti topilmadi: {raw[:200]!r}")

    obj, _end_index = decoder.raw_decode(raw, start)
    return obj


def _get_gemini_client():
    global _gemini_client
    if _gemini_client is None:
        from google import genai

        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            raise RuntimeError(
                "GEMINI_API_KEY topilmadi. Render Environment Variables'ga qo'shing "
                "(https://aistudio.google.com/apikey dan bepul olinadi)."
            )
        _gemini_client = genai.Client(api_key=api_key)
    return _gemini_client


def _call_gemini_sync(task_key: str, text: str, custom_prompt: str | None) -> str:
    from google.genai import types

    client = _get_gemini_client()
    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=_build_user_prompt(task_key, text, custom_prompt),
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            response_mime_type="application/json",
            temperature=0.3,
            max_output_tokens=3000,
            thinking_config=types.ThinkingConfig(thinking_budget=0),
        ),
    )
    return response.text


async def _evaluate_gemini(task_key: str, text: str, custom_prompt: str | None) -> dict:
    raw_text = await asyncio.to_thread(_call_gemini_sync, task_key, text, custom_prompt)
    return _extract_json(raw_text)


def _get_anthropic_client():
    global _anthropic_client
    if _anthropic_client is None:
        from anthropic import AsyncAnthropic

        api_key = os.getenv("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY topilmadi. Render Environment Variables'ga qo'shing.")
        _anthropic_client = AsyncAnthropic(api_key=api_key)
    return _anthropic_client


async def _evaluate_anthropic(task_key: str, text: str, custom_prompt: str | None) -> dict:
    client = _get_anthropic_client()
    response = await client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=2000,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": _build_user_prompt(task_key, text, custom_prompt)}],
    )
    raw_text = "".join(
        block.text for block in response.content if getattr(block, "type", "") == "text"
    )
    return _extract_json(raw_text)


async def evaluate(task_key: str, text: str, custom_prompt: str | None = None) -> dict:
    task = TASKS[task_key]

    if LLM_PROVIDER == "anthropic":
        data = await _evaluate_anthropic(task_key, text, custom_prompt)
    else:
        data = await _evaluate_gemini(task_key, text, custom_prompt)

    score = data.get("score", 0)
    try:
        score = int(score)
    except (TypeError, ValueError):
        score = 0
    data["score"] = max(0, min(task["max_score"], score))
    data["max_score"] = task["max_score"]
    data["errors"] = _sanitize_errors(data.get("errors"))

    return data


_VALID_ERROR_TYPES = {"grammar", "spelling", "run_on", "register"}


def _sanitize_errors(errors) -> list:
    if not isinstance(errors, list):
        return []
    cleaned = []
    for item in errors:
        if not isinstance(item, dict):
            continue
        err_type = str(item.get("type", "")).strip().lower()
        if err_type not in _VALID_ERROR_TYPES:
            continue
        original = str(item.get("original", "")).strip()
        correction = str(item.get("correction", "")).strip()
        explanation = str(item.get("explanation", "")).strip()
        if not original:
            continue
        # Faqat bo'sh joy (probel/qator uzilishi) bilan farq qiladigan "xato" -
        # bu abzats uzilishi artefakti, haqiqiy xato emas: tashlab yuboramiz.
        if correction and re.sub(r"\s+", "", original) == re.sub(r"\s+", "", correction):
            continue
        cleaned.append({
            "type": err_type,
            "original": original,
            "correction": correction,
            "explanation": explanation,
        })
    return cleaned


# ---------------------------------------------------------------------------
# Mavzu/topshiriq matnini generatsiya qilish (har safar yangi, original)
# ---------------------------------------------------------------------------

PROMPT_GEN_SYSTEM = """You are an expert item-writer for a CEFR Multilevel
Writing exam. Each time, invent an original, different situation or topic
(various domains: clubs, schools, companies, local organisations, public
places, technology, health, travel, etc.). The register should be neutral,
simple and natural. The task text itself MUST be written entirely in
ENGLISH (this is a language exam — candidates must read and respond to an
English-language prompt). Reply ONLY in the requested format, with no extra
commentary or explanation, and do not translate or add anything in any
other language."""


# ---------------------------------------------------------------------------
# Mavzu banklari: model erkin tanlasa, bir xil mavzularga qaytaveradi.
# Shuning uchun har safar bankdan TASODIFIY (yaqinda berilmagan) mavzu
# tanlanadi, model esa faqat shu mavzu ustida yozadi.
# ---------------------------------------------------------------------------
LETTER_SCENARIOS = [
    "a sports centre that launched a new mobile app for booking courts",
    "a community centre that started weekly cooking workshops",
    "an online language academy that updated its learning app",
    "a gym that introduced a new membership card system",
    "a hotel that renovated its restaurant and breakfast service",
    "a bookshop that started an online ordering and delivery service",
    "a university cafeteria that changed its menu and prices",
    "a cinema that introduced reserved seating and a loyalty programme",
    "a local bus company that changed its timetable and routes",
    "an airline that introduced a new online check-in app",
    "a supermarket that started self-checkout machines",
    "a coffee shop that launched a loyalty card",
    "a museum that opened a new interactive exhibition",
    "a zoo that introduced a night-time tour",
    "a swimming pool that changed its opening hours",
    "a private school that started an after-school club",
    "a language school that began evening classes",
    "a car-sharing company that opened new pick-up points",
    "a bike-rental service that added electric bikes",
    "a bank that launched a new mobile banking app",
    "a clothing store that introduced online returns",
    "a food-delivery company that changed its delivery fees",
    "a photography club that organised a weekend workshop",
    "a hiking club that planned a mountain trip",
    "a recycling company that put new sorting bins in your neighbourhood",
    "a neighbourhood committee that planned a new playground in the park",
    "a theatre that started student discount tickets",
    "a music school that launched online lessons",
    "a dental clinic that introduced online appointments",
    "a pharmacy that started home delivery",
    "a travel agency that began offering city-break packages",
    "a concert hall that changed its ticket system",
    "a shopping centre that opened a new food court",
    "a co-working space that introduced day passes",
    "a yoga studio that started morning classes",
    "a volunteer organisation that is looking for helpers for a charity event",
    "a town council that introduced free public wifi",
    "an electronics shop that launched a repair service",
    "a taxi app that added a new payment method",
    "a student dormitory that installed a new laundry system",
    "an online learning platform that released a course on digital skills",
    "a company that introduced flexible working hours for its staff",
    "a restaurant that launched a new vegetarian menu",
    "a train operator that started a quiet carriage",
    "a school that organised an international exchange programme",
    "a fitness app that introduced group challenges",
    "a language exchange club that began weekly meetings",
    "a festival organiser that moved the event to a new location",
    "a car repair garage that introduced online booking",
    "a childcare centre that extended its opening hours",
    "a university that opened its study rooms 24 hours a day during exams",
    "a farmers' market that opened in your area",
    "a cooking school that started a baking course",
    "an art gallery that began offering evening tours",
    "a ski resort that introduced a new ticket pass",
    "a mobile phone company that changed its internet packages",
    "a public transport app that added live bus tracking",
    "a local newspaper that launched a readers' feedback page",
    "a charity shop that is asking for clothing donations",
    "a swimming club that organised a competition for beginners",
    "a board-game cafe that opened near your home",
    "an e-book service that introduced a monthly subscription",
    "a computer club that started coding lessons for teenagers",
    "a campsite that added new facilities",
    "a garden centre that started plant workshops",
    "a pet shelter that is looking for foster families",
    "a wedding hall that updated its booking policy",
    "a tutoring centre that launched an online homework helper",
    "a car park operator that introduced payment by app",
    "a tourist information office that created a visitor survey",
    "a youth centre that opened a new games room",
    "a book club that changed its meeting day",
    "a hospital that introduced a new visitor policy",
    "a post office that launched parcel lockers",
    "a cleaning service that offered a discount to new customers",
    "a driving school that introduced an online theory course",
    "a university that opened a new sports hall for students",
    "a start-up that is testing a new language-learning game",
    "a holiday camp that planned a summer programme for teenagers",
]

ESSAY_TOPICS = [
    "standardized testing in schools", "homeschooling versus traditional schooling",
    "university tuition fees", "homework in schools", "online learning versus classroom learning",
    "taking a gap year before university", "teaching coding in all schools",
    "grades and student stress", "bilingual education", "free university education",
    "the advantages of artificial intelligence", "the risks of artificial intelligence",
    "social media and society", "screen time for children", "self-driving cars",
    "robots replacing human jobs", "digital money and cryptocurrency",
    "privacy and online surveillance", "video games and violence", "influencers and online fame",
    "fake news and media literacy", "space exploration", "genetic engineering",
    "wearable health technology", "climate change", "plastic pollution",
    "renewable energy sources", "deforestation", "overpopulation", "water shortage",
    "protecting wildlife", "fast fashion", "electric cars", "nuclear energy",
    "recycling programmes", "air pollution in big cities", "healthy lifestyle habits",
    "the fast food industry", "mental health awareness", "lack of sleep in modern life",
    "vaccination policies", "alternative medicine", "obesity", "stress at work",
    "ageing populations and healthcare", "organic food", "gender equality at work",
    "the gap between rich and poor", "immigration", "freedom of speech",
    "crime and punishment", "reducing poverty", "minimum wage", "volunteer work",
    "single-parent families", "arranged marriage versus love marriage",
    "traditional culture versus modern life", "disappearing languages",
    "protecting cultural heritage", "animal rights", "zoos", "working from home",
    "the four-day working week", "freelancing and the gig economy",
    "companies and social responsibility", "retirement age", "advertising aimed at children",
    "borrowing money and financial education", "automation and the future of jobs",
    "work-life balance", "public transport versus private cars", "city growth and urbanization",
    "tourism and local communities", "space tourism", "traffic jams in cities",
    "living in a big city versus a small town", "smartphones in schools",
    "libraries in the digital age", "e-books versus printed books",
    "reality TV", "beauty standards and social pressure", "minimalism and consumer culture",
    "compulsory voting", "the role of government in private life",
    "globalization and local businesses", "learning a second language",
    "historical sites and tourism", "the importance of team sports",
    "money and happiness", "the influence of celebrities", "online shopping versus shopping in stores",
    "children and household chores", "the benefits of reading", "street food and healthy eating",
]

_ESSAY_TEXT_TYPES = ["blog post", "blog post", "forum post", "article"]

_RECENT = {"letter": deque(maxlen=25), "essay": deque(maxlen=30)}


def _pick_fresh(items: list, kind: str) -> str:
    """Bankdan tasodifiy, YAQINDA berilmagan elementni tanlaydi."""
    recent = _RECENT[kind]
    pool = [x for x in items if x not in recent] or list(items)
    choice = random.choice(pool)
    recent.append(choice)
    return choice


def _letter_email_instruction(scenario: str) -> str:
    """Task 1.1 va 1.2 uchun UMUMIY email xabarni generatsiya qilish ko'rsatmasi.
    Haqiqiy imtihonda ikkala xatga ham bir xil email keladi; faqat xat yozish
    ko'rsatmasi (norasmiy / rasmiy) farq qiladi."""
    return """Follow the EXAMPLE below closely in structure and style, but write a
COMPLETELY DIFFERENT, ORIGINAL situation. Write ENTIRELY IN ENGLISH.

EXAMPLE:
---
Hello,

Our city library has introduced a new online membership system. Some of our
members have been having trouble logging in. We would like to ask you to:
1. Describe how you registered on the new system.
2. Describe any problems you encountered.
3. Suggest how the system could be improved.

Best regards,
The City Library Team
---

NOW write your own original message of the same kind. The organisation and the
situation are given at the very end of these instructions (do NOT reuse the
library topic). Rules:
- A short greeting, two short sentences that describe the situation, exactly 3
  clearly numbered points the reader is asked to write about, and a short
  sign-off with the organisation's name.
- The whole message must be under 75 words.
- Write ONLY the message itself. Do NOT add any instruction about writing a
  letter, no heading, no commentary, and not the word EXAMPLE.""" + (
        f"\n\nORGANISATION AND SITUATION FOR THIS MESSAGE (use exactly this): {scenario}."
    )


# Ikkala xatga BIR XIL email keladi, farqi faqat shu ko'rsatmada:
# 1.1 - norasmiy (do'stga), 1.2 - rasmiy (menejerga).
_LETTER_TASK_INSTRUCTIONS = {
    "1.1": "Write an informal letter to your friend about your experience and feelings. Address all 3 points. Write about 50 words.",
    "1.2": "Write a formal letter to the manager of the organisation. Address all 3 points. Write 120-150 words.",
}


def _essay_prompt_instruction(topic: str, text_type: str) -> str:
    """Task 2 uchun QISQA shart (Multilevel formati): kontekst + savol +
    standart yakuniy ko'rsatma."""
    return """Write ONE short writing task in the style of the EXAMPLE below.
Write ENTIRELY IN ENGLISH.

EXAMPLE:
---
Many people can no longer imagine life without social media. Do you think social media brings more benefit or harm to our lives? Give your opinion and support it with examples. Write your blog post.
---

NOW write your own original task on the subject given at the very end of these
instructions (do NOT write about the subject of the example). Rules:
- 3 or 4 short sentences: one sentence that sets the context, one question that
  asks for an opinion, then the closing instruction "Give your opinion and
  support it with examples." followed by the final sentence given at the end
  of these instructions.
- The whole task must be between 30 and 45 words. NEVER write more than 45 words.
- Write ONLY the task text, with no heading, no commentary, and not the word
  EXAMPLE.""" + (
        f"\n\nSUBJECT OF THE TASK (the task must be about this): {topic}"
        f"\nFINAL SENTENCE (use exactly): Write your {text_type}."
    )


def _clean_letter_email(text: str) -> str:
    """Model ba'zan '---' chiziqlari yoki oxiriga xat yozish ko'rsatmasini
    qo'shib yuboradi - ularni olib tashlaydi (ko'rsatma alohida qo'shiladi)."""
    lines = [ln for ln in text.strip().splitlines() if ln.strip() != "---"]
    paragraphs = "\n".join(lines).strip().split("\n\n")
    while len(paragraphs) > 1 and paragraphs[-1].strip().lower().startswith(("write ", "task")):
        paragraphs.pop()
    return "\n\n".join(p.strip() for p in paragraphs).strip()


def _call_gemini_plain_sync(instruction: str) -> str:
    from google.genai import types

    client = _get_gemini_client()
    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=instruction,
        config=types.GenerateContentConfig(
            system_instruction=PROMPT_GEN_SYSTEM,
            temperature=0.8,
            max_output_tokens=2000,
            thinking_config=types.ThinkingConfig(thinking_budget=0),
        ),
    )
    return response.text


async def _generate_gemini_prompt(instruction: str) -> str:
    return await asyncio.to_thread(_call_gemini_plain_sync, instruction)


async def _generate_anthropic_prompt(instruction: str) -> str:
    client = _get_anthropic_client()
    response = await client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=500,
        system=PROMPT_GEN_SYSTEM,
        messages=[{"role": "user", "content": instruction}],
    )
    return "".join(
        block.text for block in response.content if getattr(block, "type", "") == "text"
    )


async def _generate_text(instruction: str) -> str:
    if LLM_PROVIDER == "anthropic":
        text = await _generate_anthropic_prompt(instruction)
    else:
        text = await _generate_gemini_prompt(instruction)
    return (text or "").strip()


async def _generate_with_length_guard(
    instruction: str, min_words: int, max_words: int, target_words: int,
    cleaner=None, attempts: int = 3,
) -> str:
    """Matnni generatsiya qiladi; juda uzun/qisqa chiqsa, qayta so'raydi (eng
    ko'pi bilan `attempts` marta). Hammasi me'yordan chiqsa, maqsadli so'z
    soniga eng yaqinini qaytaradi."""
    candidates = []
    for _ in range(attempts):
        text = await _generate_text(instruction)
        if cleaner:
            text = cleaner(text)
        n = len(text.split())
        if min_words <= n <= max_words:
            return text
        if n:
            candidates.append((abs(n - target_words), text))
    return min(candidates)[1] if candidates else ""


# ---------------------------------------------------------------------------
# Task 1.1 va 1.2 uchun umumiy email: foydalanuvchi bo'yicha juftlash
# ---------------------------------------------------------------------------
# Qoida: foydalanuvchi uchun yaratilgan email avval bir vazifada (masalan 1.1),
# keyin ikkinchisida (1.2) ham ko'rsatiladi. Agar shu vazifa shu email bilan
# allaqachon ishlatilgan bo'lsa (yoki "yangi mavzu" so'ralsa), YANGI email
# yaratiladi. Tartib teskari bo'lsa (avval 1.2, keyin 1.1) ham xuddi shunday.
_LETTER_CACHE: dict = {}
_LETTER_CACHE_TTL = 6 * 3600  # soniya
_LETTER_CACHE_MAX = 1000


def _prune_letter_cache(now: float):
    if len(_LETTER_CACHE) < _LETTER_CACHE_MAX:
        return
    for key in [k for k, v in _LETTER_CACHE.items() if now - v["ts"] > _LETTER_CACHE_TTL]:
        _LETTER_CACHE.pop(key, None)
    if len(_LETTER_CACHE) >= _LETTER_CACHE_MAX:
        oldest = sorted(_LETTER_CACHE.items(), key=lambda kv: kv[1]["ts"])
        for key, _ in oldest[: _LETTER_CACHE_MAX // 2]:
            _LETTER_CACHE.pop(key, None)


# ---------------------------------------------------------------------------
# Juftlashni qayta ishga tushishdan himoya qilish (Postgres/Supabase)
# ---------------------------------------------------------------------------
# Juftlash ma'lumoti xotirada VA bazada saqlanadi. Server qayta ishga
# tushsa (masalan deploy paytida), xotira tozalanadi, lekin baza saqlanib
# qoladi - shuning uchun 1.1 va 1.2 baribir bir xil email oladi. Baza
# ishlamasa yoki DATABASE_URL yo'q bo'lsa, tizim faqat xotira bilan ishlayveradi.
_DB_POOL = None
_DB_RETRY_AFTER = 0.0


async def _letter_db():
    global _DB_POOL, _DB_RETRY_AFTER
    if _DB_POOL is not None:
        return _DB_POOL
    url = os.getenv("DATABASE_URL")
    if not url or time.time() < _DB_RETRY_AFTER:
        return None
    try:
        import asyncpg

        # statement_cache_size=0 - Supabase "Transaction pooler" uchun zarur
        pool = await asyncpg.create_pool(
            url, min_size=1, max_size=2, statement_cache_size=0,
            timeout=8, command_timeout=8,
        )
        async with pool.acquire() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS letter_pairs (
                    user_key TEXT PRIMARY KEY,
                    email TEXT NOT NULL,
                    used TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
        _DB_POOL = pool
        return pool
    except Exception as e:
        logger.warning("letter_pairs bazasiga ulanib bo'lmadi, faqat xotira ishlatiladi: %s", e)
        _DB_RETRY_AFTER = time.time() + 120
        return None


async def _db_load_pair(user_key: str):
    pool = await _letter_db()
    if pool is None:
        return None
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT email, used, EXTRACT(EPOCH FROM created_at) AS ts "
                "FROM letter_pairs WHERE user_key = $1",
                user_key,
            )
    except Exception as e:
        logger.warning("letter_pairs o'qishda xatolik: %s", e)
        return None
    if not row:
        return None
    return {
        "email": row["email"],
        "used": {u for u in row["used"].split(",") if u},
        "ts": float(row["ts"]),
    }


async def _db_save_pair(user_key: str, entry: dict):
    pool = await _letter_db()
    if pool is None:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO letter_pairs (user_key, email, used, created_at)
                VALUES ($1, $2, $3, to_timestamp($4::double precision))
                ON CONFLICT (user_key) DO UPDATE
                SET email = EXCLUDED.email, used = EXCLUDED.used,
                    created_at = EXCLUDED.created_at
                """,
                user_key, entry["email"], ",".join(sorted(entry["used"])), entry["ts"],
            )
    except Exception as e:
        logger.warning("letter_pairs yozishda xatolik: %s", e)


async def _get_letter_email(task_key: str, user_key, force_new: bool) -> str:
    now = time.time()
    entry = None
    if user_key is not None:
        entry = _LETTER_CACHE.get(user_key)
        if entry is None and not force_new:
            entry = await _db_load_pair(user_key)  # qayta ishga tushgan bo'lsa, bazadan tiklaymiz
            if entry:
                _LETTER_CACHE[user_key] = entry

    if (
        entry
        and not force_new
        and task_key not in entry["used"]
        and now - entry["ts"] < _LETTER_CACHE_TTL
    ):
        entry["used"].add(task_key)
        await _db_save_pair(user_key, entry)
        return entry["email"]

    email = await _generate_with_length_guard(
        _letter_email_instruction(_pick_fresh(LETTER_SCENARIOS, "letter")), min_words=30, max_words=90, target_words=65,
        cleaner=_clean_letter_email,
    )
    if email and user_key is not None:
        _prune_letter_cache(now)
        entry = {"email": email, "used": {task_key}, "ts": now}
        _LETTER_CACHE[user_key] = entry
        await _db_save_pair(user_key, entry)
    return email


async def generate_task_prompt(task_key: str, user_key=None, force_new: bool = False) -> str:
    """Berilgan vazifa uchun topshiriq matnini qaytaradi.

    - Task 1.1 / 1.2: BIR XIL email xabar + vazifaga mos ko'rsatma (norasmiy /
      rasmiy). `user_key` berilsa, email shu foydalanuvchi uchun juftlanadi.
    - Task 2: qisqa (30-45 so'z) Multilevel formatidagi shart.
    `force_new=True` bo'lsa, juftlanishdan qat'i nazar yangi email yaratiladi.
    """
    if task_key in _LETTER_TASK_INSTRUCTIONS:
        key = str(user_key) if user_key is not None else None
        email = await _get_letter_email(task_key, key, force_new)
        if not email:
            raise RuntimeError("Email xabar generatsiya qilinmadi (bo'sh javob)")
        return f"{email}\n\n{_LETTER_TASK_INSTRUCTIONS[task_key]}"

    text = await _generate_with_length_guard(
        _essay_prompt_instruction(_pick_fresh(ESSAY_TOPICS, "essay"), random.choice(_ESSAY_TEXT_TYPES)), min_words=15, max_words=55, target_words=40,
    )
    if not text:
        raise RuntimeError("Mavzu generatsiya qilinmadi (bo'sh javob)")
    return text
