import streamlit as st
import pandas as pd
from datetime import date, datetime, timedelta
import html
import unicodedata
import io
import os
import shutil
import re
import json
import sqlite3
import requests
from contextlib import closing
import fitz  # PyMuPDF
import streamlit.components.v1 as components


def _إصدار_ستريمليت():
    try:
        return tuple(int(x) for x in st.__version__.split(".")[:2])
    except Exception:
        return (0, 0)


# توافق بين الإصدارات: width="stretch" في الحديثة و use_container_width في القديمة.
عرض_كامل = {"width": "stretch"} if _إصدار_ستريمليت() >= (1, 50) else {"use_container_width": True}


# ==================================
# الحفظ الدائم (SQLite) — يبقى كل شيء بعد إغلاق التطبيق أو تحديث الصفحة
# ==================================
# ===== PERSISTENCE START =====
مسار_القاعدة = os.path.join(os.path.dirname(os.path.abspath(__file__)), "study_data.db")
مفاتيح_محفوظة = ("المواد", "ملفات_المواد", "الجدول", "المحادثة", "اسم_نموذج_Ollama", "تحليلات_المخطط", "خطة_الموضوعات", "الاختبارات")


def _اتصال():
    اتصال = sqlite3.connect(مسار_القاعدة)
    اتصال.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    return اتصال


def _مبسّط(كائن):
    """تحويل التواريخ وأنواع numpy إلى أنواع تقبلها JSON."""
    if isinstance(كائن, (date, datetime)):
        return كائن.isoformat()[:10]
    if hasattr(كائن, "item"):
        return كائن.item()
    return str(كائن)


def _إلى_json(قيمة):
    if isinstance(قيمة, pd.DataFrame):
        قيمة = {"__df__": قيمة.to_dict("records")}
    return json.dumps(قيمة, default=_مبسّط, ensure_ascii=False)


def حفظ(مفتاح):
    """حفظ عنصر واحد من session_state في قاعدة البيانات."""
    قيمة = st.session_state.get(مفتاح)
    if مفتاح == "المحادثة" and isinstance(قيمة, list):
        قيمة = قيمة[-200:]  # لا نترك السجل ينمو بلا حد
    try:
        with closing(_اتصال()) as اتصال:
            اتصال.execute(
                "INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)",
                (مفتاح, _إلى_json(قيمة))
            )
            اتصال.commit()
        st.session_state.pop("_خطأ_حفظ", None)
    except Exception as خطأ:
        st.session_state["_خطأ_حفظ"] = str(خطأ)[:200]


def تحميل_الحالة():
    """تحميل البيانات المحفوظة إلى session_state (يتجاهل أي عنصر تالف)."""
    try:
        with closing(_اتصال()) as اتصال:
            صفوف = اتصال.execute("SELECT key, value FROM kv").fetchall()
    except Exception as خطأ:
        st.session_state["_خطأ_حفظ"] = "تعذر قراءة البيانات المحفوظة: " + str(خطأ)[:200]
        return
    for مفتاح, خام in صفوف:
        if مفتاح not in مفاتيح_محفوظة:
            continue
        try:
            قيمة = json.loads(خام)
            if مفتاح == "المواد":
                for مادة in قيمة:
                    مادة["موعد الاختبار"] = date.fromisoformat(مادة["موعد الاختبار"])
            elif مفتاح in ("الجدول", "خطة_الموضوعات"):
                جدول = pd.DataFrame(قيمة.get("__df__", []))
                if not جدول.empty and "التاريخ" in جدول.columns:
                    جدول["التاريخ"] = pd.to_datetime(جدول["التاريخ"]).dt.date
                قيمة = جدول
            st.session_state[مفتاح] = قيمة
        except Exception:
            continue


def مسح_كل_البيانات():
    try:
        with closing(_اتصال()) as اتصال:
            اتصال.execute("DELETE FROM kv")
            اتصال.commit()
    except Exception as خطأ:
        st.session_state["_خطأ_حفظ"] = str(خطأ)[:200]
    for مفتاح in مفاتيح_محفوظة:
        st.session_state.pop(مفتاح, None)
# ===== PERSISTENCE END =====

# ==================================
# أدوات استخراج النص من ملفات PDF مع OCR
# ==================================

def تقييم_جودة_النص(نص):
    """تقدير مبدئي لجودة النص المستخرج، لاختبار وجود رموز تالفة أو نص فارغ."""
    if not نص or not نص.strip():
        return 0.0
    أحرف = [c for c in نص if not c.isspace()]
    if not أحرف:
        return 0.0
    صالح = sum(c.isalnum() or c in ".,:;!?()[]{}+-=*/_%#@&'\"\\<>|،؛؟ـ" for c in أحرف)
    تالف = sum(c in "�\ufffd" or 0xE000 <= ord(c) <= 0xF8FF for c in أحرف)
    return max(0.0, صالح / len(أحرف) - (تالف / len(أحرف)) * 2)


def تشغيل_OCR(صفحة):
    """تشغيل Tesseract على صورة عالية الدقة مع محاولتين لتخطيط الصفحة."""
    import pytesseract
    from PIL import Image, ImageOps, ImageEnhance, ImageFilter

    مسار_Tesseract = shutil.which("tesseract")
    if not مسار_Tesseract:
        مسار_Windows = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
        if os.path.isfile(مسار_Windows):
            مسار_Tesseract = مسار_Windows
    if not مسار_Tesseract:
        raise RuntimeError("لم يتم العثور على Tesseract. ثبّته أولاً ثم أعد تشغيل التطبيق.")

    pytesseract.pytesseract.tesseract_cmd = مسار_Tesseract
    pix = صفحة.get_pixmap(dpi=350, alpha=False)
    صورة = Image.open(io.BytesIO(pix.tobytes("png"))).convert("L")
    صورة = ImageOps.autocontrast(صورة)
    صورة = ImageEnhance.Contrast(صورة).enhance(1.35)
    صورة = صورة.filter(ImageFilter.SHARPEN)

    المحاولات = []
    for psm in (3, 6):
        نص = pytesseract.image_to_string(
            صورة, lang="ara+eng", config=f"--oem 3 --psm {psm}"
        )
        نص = unicodedata.normalize("NFC", نص)
        نص = نص.replace("\r\n", "\n").replace("\r", "\n").replace("\u00ad", "").strip()
        المحاولات.append(نص)
        # لا حاجة للمحاولة الثانية إذا كانت الأولى جيدة (توفير وقت).
        if len(نص) >= 40 and تقييم_جودة_النص(نص) >= 0.92:
            break
    return max(المحاولات, key=تقييم_جودة_النص)


def استخراج_نص_الصفحة(صفحة, فرض_OCR=False, أخطاء=None):
    """استخراج النص الرقمي، مع OCR عند الطلب أو عند الاشتباه بتلف النص.
    فشل OCR لا يُسقط الملف: نرجع للنص الأصلي ونسجّل السبب في قائمة الأخطاء."""
    نص_أصلي = صفحة.get_text("text", sort=True) or ""
    نص_أصلي = unicodedata.normalize("NFC", نص_أصلي)
    نص_أصلي = نص_أصلي.replace("\r\n", "\n").replace("\r", "\n").replace("\u00ad", "")

    قصير = len(نص_أصلي.strip()) < 40
    # الصفحة القصيرة لا تستحق OCR إلا إن كانت تحتوي صورًا (ممسوحة ضوئيًا) أو طُلب فرض OCR.
    يحتاج_OCR = (
        فرض_OCR
        or (قصير and bool(صفحة.get_images()))
        or (not قصير and تقييم_جودة_النص(نص_أصلي) < 0.88)
    )
    if not يحتاج_OCR:
        return نص_أصلي.strip(), False

    try:
        نص_OCR = تشغيل_OCR(صفحة)
    except Exception as خطأ:
        if isinstance(خطأ, ImportError):
            سبب = "ثبّت المكتبات بالأمر: pip install pytesseract pillow pymupdf"
        else:
            سبب = str(خطأ)[:300]
        if أخطاء is not None and سبب not in أخطاء:
            أخطاء.append(سبب)
        return نص_أصلي.strip(), False

    if not نص_OCR:
        return نص_أصلي.strip(), False

    # لا نستبدل النص الأصلي إلا إذا كانت نتيجة OCR أكثر إفادة أو طُلب فرض OCR.
    if فرض_OCR or تقييم_جودة_النص(نص_OCR) > تقييم_جودة_النص(نص_أصلي) + 0.03:
        return نص_OCR, True
    return نص_أصلي.strip(), False


def استخراج_محتوى_PDF(ملف_PDF, فرض_OCR=False, تقدم=None):
    """استخراج صفحات PDF. يرجع: النص، عدد الصفحات، عدد صفحات OCR، قائمة أخطاء OCR."""
    مستند = fitz.open(stream=ملف_PDF.getvalue(), filetype="pdf")
    نص_الصفحات = []
    عدد_صفحات_OCR = 0
    أخطاء = []
    try:
        عدد_الصفحات = len(مستند)
        for رقم_الصفحة, صفحة in enumerate(مستند, start=1):
            نص, استخدم_OCR = استخراج_نص_الصفحة(صفحة, فرض_OCR=فرض_OCR, أخطاء=أخطاء)
            if استخدم_OCR:
                عدد_صفحات_OCR += 1
            if نص:
                نص_الصفحات.append(f"--- الصفحة {رقم_الصفحة} ---\n{نص}")
            if تقدم:
                تقدم(رقم_الصفحة / عدد_الصفحات)
    finally:
        مستند.close()
    return "\n\n".join(نص_الصفحات).strip(), عدد_الصفحات, عدد_صفحات_OCR, أخطاء


# ==================================
# محرك استرجاع محتوى المحاضرات (RAG)
# ==================================

_ترقيم_الصفحات = re.compile(r"--- الصفحة (\d+) ---")


def تطبيع_عربي(نص):
    """توحيد الشكل الإملائي العربي لتحسين البحث (لا يغيّر النص المعروض للطالب)."""
    نص = unicodedata.normalize("NFKC", نص or "")
    نص = re.sub(r"[\u064B-\u065F\u0670\u0640]", "", نص)  # التشكيل والتطويل
    نص = re.sub(r"[أإآٱ]", "ا", نص)
    return نص.replace("ى", "ي").replace("ة", "ه")


def تقطيع_للبحث(نص):
    """تقطيع إلى كلمات مع إزالة بسيطة لبادئات العربية (ال، وال، بال، لل...)."""
    كلمات = re.findall(r"\w+", تطبيع_عربي(نص).lower())
    ناتج = []
    for ك in كلمات:
        if len(ك) > 5 and ك[:3] in ("وال", "بال", "كال", "فال"):
            ك = ك[3:]
        elif len(ك) > 4 and (ك.startswith("ال") or ك.startswith("لل")):
            ك = ك[2:]
        ناتج.append(ك)
    return ناتج


def تقسيم_النص_إلى_مقاطع(النص, حجم=1000, تداخل=150):
    """تقسيم النص إلى مقاطع مع حفظ نطاق الصفحات لكل مقطع (مثل 3 أو 3–4). يرجع قائمة (مقطع, صفحة)."""
    import bisect
    النص = (النص or "").strip()
    if not النص:
        return []
    علامات = [(m.start(), int(m.group(1))) for m in _ترقيم_الصفحات.finditer(النص)]
    مواضع = [x[0] for x in علامات]

    def صفحة_عند(موضع):
        i = bisect.bisect_right(مواضع, موضع) - 1
        return علامات[i][1] if i >= 0 else None

    المقاطع = []
    بداية = 0
    while بداية < len(النص):
        نهاية = min(بداية + حجم, len(النص))
        if نهاية < len(النص):
            حد = النص.rfind("\n", بداية + حجم // 2, نهاية)
            if حد > بداية:
                نهاية = حد
        خام = النص[بداية:نهاية]
        جزء = خام.strip()
        if جزء:
            إزاحة = len(خام) - len(خام.lstrip())
            أول = صفحة_عند(بداية + إزاحة)
            آخر = صفحة_عند(max(بداية, نهاية - 1))
            if أول is None:
                تسمية = None
            elif آخر is None or آخر == أول:
                تسمية = str(أول)
            else:
                تسمية = f"{أول}–{آخر}"
            المقاطع.append((جزء, تسمية))
        if نهاية >= len(النص):
            break
        بداية = max(نهاية - تداخل, بداية + 1)
    return المقاطع


@st.cache_resource(show_spinner=False, max_entries=8)
def بناء_فهرس(النص):
    """بناء فهرس TF-IDF مرة واحدة لكل نص (يُخزَّن مؤقتًا بدل إعادة بنائه مع كل سؤال)."""
    المقاطع = تقسيم_النص_إلى_مقاطع(النص)
    if not المقاطع:
        return [], None, None
    try:
        from sklearn.feature_extraction.text import TfidfVectorizer
        المتجهات = TfidfVectorizer(
            tokenizer=تقطيع_للبحث,
            token_pattern=None,
            lowercase=False,
            ngram_range=(1, 2),
            max_features=30000,
        )
        المصفوفة = المتجهات.fit_transform([جزء for جزء, _ in المقاطع])
        return المقاطع, المتجهات, المصفوفة
    except Exception:
        return المقاطع, None, None


def استرجاع_المقاطع(سؤال, النص, عدد=4):
    """استرجاع أكثر المقاطع صلة بالسؤال. يرجع قائمة (مقطع, درجة, صفحة)."""
    المقاطع, المتجهات, المصفوفة = بناء_فهرس(النص)
    if not المقاطع:
        return []
    if المتجهات is not None:
        try:
            from sklearn.metrics.pairwise import cosine_similarity
            الدرجات = cosine_similarity(المتجهات.transform([سؤال]), المصفوفة).ravel()
            الترتيب = الدرجات.argsort()[::-1][:عدد]
            return [
                (المقاطع[i][0], float(الدرجات[i]), المقاطع[i][1])
                for i in الترتيب if الدرجات[i] > 0
            ]
        except Exception:
            pass
    # بديل بسيط إذا لم تكن scikit-learn مثبتة.
    كلمات = set(تقطيع_للبحث(سؤال))
    نتائج = []
    for جزء, صفحة in المقاطع:
        درجة = len(كلمات & set(تقطيع_للبحث(جزء)))
        if درجة:
            نتائج.append((جزء, float(درجة), صفحة))
    return sorted(نتائج, key=lambda x: x[1], reverse=True)[:عدد]



# ==================================
# بوابة الذكاء الاصطناعي للاستضافة: Gemini API فقط
# ==================================
def _مفتاح_Gemini_للنشر():
    """اقرأ المفتاح من Streamlit Secrets أو متغير بيئة، ولا تعرضه للمستخدم."""
    try:
        قيمة = st.secrets.get("GEMINI_API_KEY", "")
    except Exception:
        قيمة = ""
    return (قيمة or os.environ.get("GEMINI_API_KEY", "")).strip()


def _طلب_نموذج_AI(رسائل, المهمة="محادثة", اسم_نموذج_محلي="qwen2.5:1.5b", حرارة=0.2, حد_المخرجات=1200, مهلة=180, JSON_مطلوب=False, مزود_محدد=None):
    """نسخة الاستضافة: Gemini API فقط، دون أي اتصال بـ Ollama أو Grok."""
    key = _مفتاح_Gemini_للنشر()
    if not key:
        return None, "مفتاح Gemini غير مضبوط. أضفه في Streamlit Secrets باسم GEMINI_API_KEY."
    model = st.session_state.get("نموذج_Gemini", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
    system = "\\n".join(m["content"] for m in رسائل if m["role"] == "system")
    contents = []
    for m in رسائل:
        if m["role"] == "system":
            continue
        contents.append({
            "role": "model" if m["role"] == "assistant" else "user",
            "parts": [{"text": m["content"]}]
        })
    payload = {
        "contents": contents,
        "generationConfig": {
            "temperature": حرارة,
            "maxOutputTokens": حد_المخرجات
        }
    }
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    if JSON_مطلوب:
        payload["generationConfig"]["responseMimeType"] = "application/json"
    try:
        resp = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            params={"key": key},
            json=payload,
            timeout=مهلة
        )
        if not resp.ok:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:350]}")
        parts = resp.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])
        answer = "\\n".join(x.get("text", "") for x in parts).strip()
        if not answer:
            raise RuntimeError("رد Gemini فارغ أو لم يتضمن نصاً.")
        return answer, "Gemini"
    except Exception as e:
        return None, f"Gemini: {str(e)[:350]}"

def توليد_رد_المدرس(سؤال, النص, اسم_النموذج="qwen2.5:1.5b", نمط="شرح", سجل=None):
    """إرسال المقاطع المسترجعة إلى Ollama المحلي؛ لا يخترع إجابة عند غياب المصدر."""
    عدد_المقاطع = {"تلخيص": 6, "اختبار": 6}.get(نمط, 4)
    النتائج = استرجاع_المقاطع(سؤال, النص, عدد=عدد_المقاطع)

    # التلخيص والاختبار لا يحتاجان كلمات مطابقة: نأخذ مقاطع موزعة على المحاضرة.
    if not النتائج and نمط in ("تلخيص", "اختبار"):
        المقاطع = بناء_فهرس(النص)[0]
        if المقاطع:
            خطوة = max(1, len(المقاطع) // عدد_المقاطع)
            النتائج = [(ج, 0.0, ص) for ج, ص in المقاطع[::خطوة][:عدد_المقاطع]]

    if not النتائج:
        return "لم أجد في المحاضرة مقطعًا مرتبطًا بسؤالك بدرجة كافية. جرّب استخدام مصطلح وارد في الملف أو ارفع المحاضرة الصحيحة.", []

    سياق = "\n\n---\n\n".join(
        (f"[الصفحة {صفحة}]\n{جزء}" if صفحة else جزء) for جزء, درجة, صفحة in النتائج
    )
    تعليمات_النمط = {
        "شرح": "اشرح المفهوم خطوة بخطوة بلغة الطالب، وعرّف المصطلحات وقدم مثالًا إذا كان السياق يدعم ذلك.",
        "تلخيص": "لخّص المقاطع في نقاط مرتبة، مع إبراز المصطلحات والأفكار الأساسية دون إضافة معلومات غير موجودة.",
        "اختبار": "أنشئ 5 أسئلة اختيار من متعدد من المقاطع فقط، مع أربعة خيارات لكل سؤال، ثم ضع مفتاح الإجابة في نهاية الرد.",
        "سؤال وجواب": "أجب مباشرة وبوضوح عن سؤال الطالب، واشرح سبب الإجابة اعتمادًا على المقاطع."
    }
    system_prompt = (
        "أنت مدرس شخصي تفاعلي وصبور، وتابع للحوار كمدرس بشري. أجب باللغة التي يستخدمها الطالب، ويمكنك التعامل مع العربية والإنجليزية معًا. "
        "اعتمد حصريًا على سياق المحاضرة المرفق. لا تخترع حقائق أو مراجع. إذا لم تتضمن المقاطع الإجابة، "
        "صرّح بأن المعلومات غير موجودة في الجزء المسترجع واطلب من الطالب تحديد الصفحة أو رفع مصدر إضافي. "
        "حافظ على الأكواد والمصطلحات الإنجليزية كما هي. إذا كان سؤال الطالب متابعة مثل (لم أفهم، لماذا، أعطني مثالاً آخر)، فافهم مرجعه من سجل الحوار ولا تبدأ من الصفر. لا تكرر الشرح السابق حرفياً؛ غيّر طريقة الشرح أو المثال. اسأل سؤال تحقق قصيراً عند ملاءمته، ولا تفرضه في كل رد. " + تعليمات_النمط.get(نمط, تعليمات_النمط["شرح"])
    )

    # آخر رسائل المحادثة (بدون قائمة المصادر المضافة للعرض) ليفهم النموذج المتابعة.
    تاريخ = []
    for رسالة in (سجل or [])[-6:]:
        if رسالة.get("role") in ("user", "assistant"):
            محتوى = رسالة.get("content", "").split("\n\n---\n**المقاطع")[0].strip()
            if محتوى:
                تاريخ.append({"role": رسالة["role"], "content": محتوى})
    while تاريخ and تاريخ[0]["role"] != "user":
        تاريخ.pop(0)

    رسائل = [{"role": "system", "content": system_prompt}] + تاريخ + [
        {"role": "user", "content": f"سؤال الطالب: {سؤال}\n\nسياق المحاضرة:\n{سياق}"}
    ]
    try:
        answer, مزود_مستخدم = _طلب_نموذج_AI(رسائل, المهمة="محادثة", اسم_نموذج_محلي=اسم_النموذج, حرارة=0.25, حد_المخرجات=1400, مهلة=180)
        if not answer:
            return "تعذر الحصول على رد من مزودي الذكاء الاصطناعي: " + str(مزود_مستخدم), النتائج
        return answer + f"\n\n_المحرك المستخدم: {مزود_مستخدم}_", النتائج
    except requests.exceptions.ConnectionError:
        return ("تعذر الاتصال بخدمة Gemini API. تحقق من مفتاح GEMINI_API_KEY واتصال الإنترنت وحدود الاستخدام."), []
    except requests.exceptions.Timeout:
        return "انتهت مهلة الانتظار (180 ثانية). جرّب نموذجًا أصغر أو سؤالًا أقصر.", []
    except Exception as error:
        return "حدث خطأ أثناء الاتصال بـ Gemini: " + str(error)[:500], []


# ==================================
# 1. إعدادات التطبيق والتصميم الداكن الحديث
# ==================================

st.set_page_config(
    page_title="المساعد الدراسي الذكي",
    page_icon="🎓",
    layout="wide",
    initial_sidebar_state="expanded"
)

# حقن CSS مخصص لواجهة داكنة (Dark Mode) عالية التباين وواضحة جداً
st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700;800&display=swap');

html, body, p, h1, h2, h3, h4, h5, h6, label, input, textarea, button, .stMarkdown {
    font-family: 'Cairo', sans-serif !important;
}

/* خلفية التطبيق الرئيسية الداكنة */
html, body, [data-testid="stAppViewContainer"], .main {
    direction: rtl;
    text-align: right;
    background-color: #0b0f19 !important;
    color: #f8fafc !important;
}

/* الشريط الجانبي الداكن */
[data-testid="stSidebar"] {
    direction: rtl;
    text-align: right;
    background-color: #111827 !important;
    border-left: 1px solid #1f2937 !important;
}

/* ضمان وضوح جميع النصوص والعناوين والتسميات */
h1, h2, h3, h4, h5, h6, p, span, label, div, .stMarkdown {
    color: #f1f5f9 !important;
    text-align: right;
}

/* نصوص التوضيح (Captions) بلون رمادي فاتح واضح */
[data-testid="stCaptionContainer"], .stCaption {
    color: #94a3b8 !important;
}

/* حقول الإدخال (Text Input, Number Input, Date Input) */
input, textarea, select, [data-baseweb="input"], [data-baseweb="base-input"] {
    background-color: #1e293b !important;
    color: #ffffff !important;
    border-color: #334155 !important;
    border-radius: 10px !important;
}

/* تصميم البطاقات الإحصائية التفاعلية (Glassmorphism Dark) */
.metric-card {
    background: linear-gradient(145deg, #161e31 0%, #1e293b 100%);
    padding: 22px;
    border-radius: 16px;
    border: 1px solid #334155;
    border-right: 5px solid #38bdf8;
    box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.4);
    margin-bottom: 15px;
    transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
}
.metric-card:hover {
    transform: translateY(-5px);
    border-color: #38bdf8;
    box-shadow: 0 15px 30px -5px rgba(56, 189, 248, 0.2);
}
.metric-title {
    color: #94a3b8 !important;
    font-size: 1rem;
    font-weight: 600;
    margin-bottom: 8px;
}
.metric-value {
    color: #ffffff !important;
    font-size: 2.2rem;
    font-weight: 800;
    text-shadow: 0 2px 10px rgba(56, 189, 248, 0.3);
}

/* تصميم بطاقة الترحيب العلوية بتدرج نيون عصري */
.hero-banner {
    background: linear-gradient(135deg, #1e1b4b 0%, #312e81 50%, #4c1d95 100%);
    padding: 28px 32px;
    border-radius: 20px;
    border: 1px solid #4338ca;
    margin-bottom: 28px;
    box-shadow: 0 12px 30px -5px rgba(79, 70, 229, 0.35);
}
.hero-banner h1 {
    color: #ffffff !important;
    font-size: 2rem !important;
    font-weight: 800 !important;
    margin-bottom: 8px !important;
}
.hero-banner p {
    color: #c7d2fe !important;
    font-size: 1.05rem !important;
    margin: 0 !important;
}

/* تحسين الأزرار وتأثيرات التفاعل */
.stButton button {
    border-radius: 12px !important;
    font-weight: 700 !important;
    padding: 0.6rem 1.4rem !important;
    border: 1px solid #6366f1 !important;
    background: linear-gradient(135deg, #4f46e5 0%, #6366f1 100%) !important;
    color: #ffffff !important;
    transition: all 0.25s ease !important;
    box-shadow: 0 4px 12px rgba(79, 70, 229, 0.3) !important;
}
.stButton button:hover {
    background: linear-gradient(135deg, #6366f1 0%, #818cf8 100%) !important;
    transform: translateY(-2px) !important;
    box-shadow: 0 8px 20px rgba(99, 102, 241, 0.5) !important;
}

/* شارات الصعوبة عالية التباين للوضع الداكن */
.badge-easy {
    background-color: rgba(16, 185, 129, 0.2);
    color: #34d399 !important;
    border: 1px solid #10b981;
    padding: 3px 12px;
    border-radius: 20px;
    font-size: 0.85rem;
    font-weight: 700;
}
.badge-med {
    background-color: rgba(245, 158, 11, 0.2);
    color: #fbbf24 !important;
    border: 1px solid #f59e0b;
    padding: 3px 12px;
    border-radius: 20px;
    font-size: 0.85rem;
    font-weight: 700;
}
.badge-hard {
    background-color: rgba(244, 63, 94, 0.2);
    color: #fb7185 !important;
    border: 1px solid #f43f5e;
    padding: 3px 12px;
    border-radius: 20px;
    font-size: 0.85rem;
    font-weight: 700;
}

/* الحاويات ذات الحدود (Containers & Expanders) */
[data-testid="stVerticalBlockBorderWrapper"], [data-testid="stExpander"] {
    background-color: #131a2a !important;
    border-color: #263147 !important;
    border-radius: 16px !important;
}

/* إخفاء القائمة العلوية الافتراضية لـ Streamlit */
#MainMenu {visibility: hidden;}
footer {visibility: hidden;}
header {background-color: transparent !important;}
</style>
""", unsafe_allow_html=True)


# ==================================
# 2. تهيئة بيانات الجلسة
# ==================================

if "المواد" not in st.session_state:
    st.session_state["المواد"] = []

if "الجدول" not in st.session_state:
    st.session_state["الجدول"] = pd.DataFrame()

if "ملفات_المواد" not in st.session_state:
    st.session_state["ملفات_المواد"] = {}

if "تحليلات_المخطط" not in st.session_state:
    st.session_state["تحليلات_المخطط"] = {}

if "المحادثة" not in st.session_state:
    st.session_state["المحادثة"] = [
        {"role": "assistant", "content": "أهلاً بك يا بطل! 👋 أنا مدرسك الذكي. اسألني عن أي درس أو مفهوم وسأشرحه لك ببساطة."}
    ]

if "الاختبارات" not in st.session_state:
    st.session_state["الاختبارات"] = {}


# تحميل البيانات المحفوظة مرة واحدة في بداية كل جلسة.
if "_حُمّلت_البيانات" not in st.session_state:
    تحميل_الحالة()
    st.session_state["_حُمّلت_البيانات"] = True


def توليد_اختبار_من_المحاضرة(اسم_المادة, النص, اسم_النموذج="qwen2.5:1.5b", عدد_الأسئلة=5, مستوى="متوسط"):
    """إنشاء اختبار JSON من نص المحاضرة فقط عبر Ollama المحلي."""
    if not النص or len(النص.strip()) < 80:
        return None, "النص المستخرج من المحاضرة قصير جداً لإنشاء اختبار موثوق."
    سياق = النص[:14000]
    تعليمات = f"""أنشئ اختباراً تعليمياً باللغة العربية اعتماداً حصراً على نص المحاضرة التالي.
المادة: {اسم_المادة}
عدد الأسئلة: {عدد_الأسئلة}
المستوى: {مستوى}
أخرج JSON صالحاً فقط دون Markdown أو أي نص قبله أو بعده، بالشكل التالي:
{{"questions":[{{"question":"نص السؤال","options":["أ","ب","ج","د"],"answer":0,"explanation":"شرح مختصر مستند إلى المحاضرة","topic":"الموضوع","source_quote":"عبارة قصيرة داعمة من المحاضرة"}}]}}
قواعد مهمة:
- answer رقم صحيح من 0 إلى 3 يمثل موضع الخيار الصحيح.
- أربعة خيارات مختلفة لكل سؤال.
- لا تكرر الأسئلة ولا تخترع معلومات خارج النص.
- اجعل الأسئلة متنوعة وتقيس الفهم وليس الحفظ فقط.
- اجعل الشرح واضحاً، وإذا تعذر دعم سؤال من النص فلا تنشئه.
نص المحاضرة:
{سياق}
"""
    try:
        raw, مزود_مستخدم = _طلب_نموذج_AI(
            [{"role":"system","content":"أنت منشئ اختبارات دقيق. أخرج JSON صالحاً فقط."}, {"role":"user","content":تعليمات}],
            المهمة="اختبار", اسم_نموذج_محلي=اسم_النموذج, حرارة=0.2, حد_المخرجات=1800, مهلة=240, JSON_مطلوب=True
        )
        if not raw:
            return None, "تعذر إنشاء الاختبار: " + str(مزود_مستخدم)
        # تقبل JSON حتى لو أضاف النموذج سياج Markdown بالخطأ.
        raw=re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I)
        data=json.loads(raw)
        questions=data.get("questions",[]) if isinstance(data,dict) else []
        clean=[]
        for q in questions:
            if not isinstance(q,dict):
                continue
            options=q.get("options",[])
            try:
                answer=int(q.get("answer",-1))
            except (TypeError,ValueError):
                continue
            question=str(q.get("question","")).strip()
            if question and isinstance(options,list) and len(options)==4 and 0<=answer<4:
                clean.append({"question":question,"options":[str(x) for x in options],
                              "answer":answer,"explanation":str(q.get("explanation","")).strip(),
                              "topic":str(q.get("topic",اسم_المادة)).strip(),
                              "source_quote":str(q.get("source_quote","")).strip()})
        if not clean:
            return None,"لم يُرجع النموذج أسئلة صالحة. أعد المحاولة أو اختر محاضرة أقصر وأكثر وضوحاً."
        return {"subject":اسم_المادة,"created_at":datetime.now().strftime("%Y-%m-%d %H:%M"),
                "questions":clean,"answers":{},"submitted":False,"score":None},None
    except requests.exceptions.ConnectionError:
        return None,"تعذر الاتصال بـ Ollama. افتح Ollama وتأكد من تشغيل النموذج."
    except requests.exceptions.Timeout:
        return None,"استغرق إنشاء الاختبار وقتاً طويلاً. جرّب عدداً أقل من الأسئلة أو محاضرة أقصر."
    except (json.JSONDecodeError,ValueError) as e:
        return None,"تعذر قراءة JSON الذي أنشأه النموذج. أعد المحاولة. التفاصيل: "+str(e)[:180]
    except Exception as e:
        return None,"حدث خطأ أثناء إنشاء الاختبار: "+str(e)[:250]


# ==================================
# 3. القائمة الجانبية الحديثة
# ==================================

with st.sidebar:
    st.markdown("## 🎓 مساعدي الدراسي")
    st.caption("رفيقك الذكي للتفوق وتنظيم الوقت")
    st.divider()

    الصفحة = st.radio(
        "التنقل السريع",
        [
            "📊 لوحة التحكم",
            "📚 إدارة المواد",
            "📅 الجدول الدراسي",
            "🤖 المدرس الذكي",
            "🧠 المخطط الدراسي الذكي",
            "📝 الاختبارات الذكية"
        ],
        label_visibility="collapsed"
    )

    st.divider()
    st.markdown("⚙️ **إعدادات الدراسة**")
    الساعات_اليومية = st.slider(
        "ساعات المذاكرة اليومية",
        min_value=1,
        max_value=12,
        value=3,
        help="حدد عدد الساعات التي يمكنك تخصيصها للدراسة يومياً"
    )

    st.info(f"💡 هدفك اليومي: **{الساعات_اليومية * 60} دقيقة** من التركيز.")

    if st.session_state.get("_خطأ_حفظ"):
        st.warning("مشكلة في الحفظ: " + st.session_state["_خطأ_حفظ"])
    with st.expander("🗄️ البيانات المحفوظة"):
        st.caption("تُحفظ موادك ومحاضراتك والجدول والمحادثة تلقائيًا على جهازك في: " + مسار_القاعدة)
        تأكيد_الحذف = st.checkbox("أؤكد حذف كل البيانات المحفوظة")
        if st.button("🗑️ حذف كل البيانات", disabled=not تأكيد_الحذف, **عرض_كامل):
            مسح_كل_البيانات()
            st.rerun()


# ==================================
# 6. إنشاء الجدول الدراسي التكيفي
# ==================================

def حساب_أولويات_المواد(المواد):
    """حساب أولوية كل مادة من قرب الاختبار والصعوبة وضعف الإتقان."""
    بيانات = []
    for مادة in المواد:
        الأيام = (مادة["موعد الاختبار"] - date.today()).days
        if الأيام < 0:
            continue  # لا نخطط لمادة انتهى موعد اختبارها
        الإلحاح = 1 / (max(الأيام, 0) + 1)
        ضعف_الإتقان = 1 - (مادة["الإتقان"] / 100)
        الصعوبة = مادة["الصعوبة"] / 5
        بيانات.append({
            "المادة": مادة["المادة"],
            "الإلحاح": الإلحاح,
            "ضعف الإتقان": ضعف_الإتقان,
            "الصعوبة": الصعوبة,
            "الأيام المتبقية": الأيام
        })

    أعلى_إلحاح = max((x["الإلحاح"] for x in بيانات), default=1)
    for عنصر in بيانات:
        إلحاح_معياري = عنصر["الإلحاح"] / أعلى_إلحاح if أعلى_إلحاح else 0
        # الأوزان قابلة للضبط لاحقاً بعد تقييم بيانات الطلاب.
        عنصر["درجة الأولوية"] = (
            0.40 * إلحاح_معياري
            + 0.35 * عنصر["ضعف الإتقان"]
            + 0.25 * عنصر["الصعوبة"]
        )

    return sorted(بيانات, key=lambda x: x["درجة الأولوية"], reverse=True)


def توزيع_دقائق_اليوم(المواد_مرتبة, إجمالي_الدقائق, رقم_اليوم):
    """توزيع وقت اليوم على المواد مع حد أدنى عملي للجلسة وتدوير الأولويات."""
    if not المواد_مرتبة or إجمالي_الدقائق < 15:
        return []

    الحد_الأدنى = 15
    عدد_الجلسات = min(len(المواد_مرتبة), إجمالي_الدقائق // الحد_الأدنى)

    # تدوير نقطة البداية حتى تحصل المواد الأقل أولوية على فرص خلال الأسبوع.
    بداية = (رقم_اليوم * عدد_الجلسات) % len(المواد_مرتبة)
    مدورة = المواد_مرتبة[بداية:] + المواد_مرتبة[:بداية]
    مختارة = sorted(مدورة[:عدد_الجلسات], key=lambda x: x["درجة الأولوية"], reverse=True)

    مجموع_الأوزان = sum(x["درجة الأولوية"] for x in مختارة) or 1
    المتبقي = إجمالي_الدقائق - (عدد_الجلسات * الحد_الأدنى)
    الحصص = []

    for عنصر in مختارة:
        حصة_إضافية = int((المتبقي * عنصر["درجة الأولوية"]) / مجموع_الأوزان)
        الحصص.append({"المادة": عنصر["المادة"], "الدقائق": الحد_الأدنى + حصة_إضافية})

    # توزيع الدقائق المتبقية الناتجة عن التقريب على أول جلسة.
    الموزع = sum(x["الدقائق"] for x in الحصص)
    الحصص[0]["الدقائق"] += إجمالي_الدقائق - الموزع
    return الحصص



# ==================================
# 4. لوحة التحكم (Dashboard)
# ==================================


# ==================================
# وظائف المخطط الدراسي الذكي
# ==================================
def تحليل_محاضرة_للتخطيط(اسم_المادة, النص, اسم_النموذج="qwen2.5:1.5b"):
    """استخراج موضوعات الدراسة من نص المحاضرة باستخدام Ollama المحلي."""
    if not النص or not str(النص).strip():
        return None, "لا يوجد نص مستخرج من هذا الملف."
    النص = str(النص)
    الحد = 5000
    if len(النص) > الحد:
        جزء = الحد // 3
        عينة = (
            النص[:جزء]
            + "\n\n[مقتطف من منتصف المحاضرة]\n\n"
            + النص[len(النص)//2-جزء//2:len(النص)//2+جزء//2]
            + "\n\n[مقتطف من نهاية المحاضرة]\n\n"
            + النص[-جزء:]
        )
    else:
        عينة = النص

    تعليمات = (
        "أنت محلل تعليمي. استخرج موضوعات الدراسة الفعلية من النص. "
        "أعد JSON صالحاً فقط بالشكل "
        '{"topics":[{"title":"عنوان الموضوع","summary":"ملخص قصير","difficulty":3,'
        '"content_size":3,"conceptual_complexity":3,"importance":3,'
        '"estimated_minutes":40,"priority":3}]} '
        "كل التقييمات أعداد صحيحة من 1 إلى 5. "
        "difficulty تعني صعوبة الفهم، content_size حجم المادة الفعلية للموضوع في النص، "
        "conceptual_complexity تعقيد العلاقات أو الخطوات أو المفاهيم، importance أهمية الموضوع "
        "لفهم بقية المحاضرة. estimated_minutes تقدير وقت دراسة واقعي بين 15 و180 دقيقة، "
        "ويجب أن يختلف بين الموضوعات بحسب حجمها وصعوبتها. لا تكرر القيم نفسها لكل الموضوعات "
        "إلا إذا كان ذلك مبرراً فعلاً. استخرج 2 إلى 10 موضوعات حسب حجم النص، "
        "ولا تضف معلومات غير موجودة في المحاضرة. استخدم العربية إذا كان النص عربياً."
    )
    try:
        محتوى, مزود_مستخدم = _طلب_نموذج_AI(
            [{"role":"system","content":تعليمات}, {"role":"user","content":f"المادة: {اسم_المادة}\n\nالنص:\n{عينة}"}],
            المهمة="تحليل محاضرة", اسم_نموذج_محلي=اسم_النموذج, حرارة=0.1, حد_المخرجات=1200, مهلة=600, JSON_مطلوب=True
        )
        if not محتوى:
            return None, "تعذر تحليل المحاضرة عبر مزودي الذكاء الاصطناعي: " + str(مزود_مستخدم)
        محتوى=re.sub(r"^```(?:json)?\s*|\s*```$", "", محتوى.strip(), flags=re.I)
        بيانات = json.loads(محتوى)
        موضوعات = بيانات.get("topics", []) if isinstance(بيانات, dict) else []
        منظفة = []
        for عنصر in موضوعات:
            if not isinstance(عنصر, dict) or not str(عنصر.get("title", "")).strip():
                continue
            def تقييم_من_النموذج(المفتاح, افتراضي=3):
                try:
                    return max(1, min(5, int(عنصر.get(المفتاح, افتراضي))))
                except (ValueError, TypeError):
                    return افتراضي

            صعوبة = تقييم_من_النموذج("difficulty", 3)
            حجم = تقييم_من_النموذج("content_size", 3)
            تعقيد = تقييم_من_النموذج("conceptual_complexity", 3)
            أهمية = تقييم_من_النموذج("importance", 3)
            أولوية = تقييم_من_النموذج("priority", أهمية)
            try:
                دقائق_AI = max(15, min(180, int(عنصر.get("estimated_minutes", 40))))
            except (ValueError, TypeError):
                دقائق_AI = 40

            # تقدير مستقل يعتمد على الحجم والصعوبة والتعقيد، ثم نمزجه مع تقدير النموذج.
            دقائق_محسوبة = 10 + (حجم * 7) + (صعوبة * 6) + (تعقيد * 5)
            دقائق = round((0.55 * دقائق_AI) + (0.45 * دقائق_محسوبة))
            دقائق = max(20, min(150, دقائق))
            منظفة.append({
                "الموضوع": str(عنصر["title"]).strip()[:160],
                "الملخص": str(عنصر.get("summary", "")).strip()[:600],
                "الصعوبة": صعوبة,
                "حجم_المحتوى": حجم,
                "التعقيد_المفاهيمي": تعقيد,
                "أهمية_الموضوع": أهمية,
                "الدقائق_المقدرة": دقائق,
                "أولوية_AI": أولوية,
                "الحالة": "⏳ لم يبدأ"
            })
        if not منظفة:
            return None, "لم يتمكن النموذج من استخراج موضوعات واضحة. أعد المحاولة أو استخدم ملفاً أوضح."
        return منظفة[:12], None
    except requests.exceptions.ConnectionError:
        return None, "تعذر الاتصال بـ Ollama. تأكد من تشغيل Ollama."
    except requests.exceptions.Timeout:
        return None, "استغرق التحليل أكثر من 10 دقائق. جرّب مرة أخرى بعد التأكد من أن Ollama يعمل، أو حلّل ملفاً أصغر مؤقتاً. تم تقليل حجم النص المرسل للنموذج لتناسب إمكانيات الجهاز."
    except Exception as خطأ:
        return None, "تعذر تحليل المحاضرة: " + str(خطأ)[:300]


def حساب_أولوية_الموضوع(موضوع, مادة, تاريخ_اليوم=None):
    """درجة أولوية من 0 إلى 1: موعد الاختبار، إتقان الطالب، وصعوبة وأهمية الموضوع."""
    تاريخ_اليوم = تاريخ_اليوم or date.today()
    try:
        الأيام = max(0, (مادة["موعد الاختبار"] - تاريخ_اليوم).days)
    except Exception:
        الأيام = 14

    استعجال_الاختبار = max(0.0, 1.0 - min(الأيام, 30) / 30)
    ضعف_الإتقان = 1.0 - max(0.0, min(100.0, float(مادة.get("الإتقان", 50)))) / 100
    صعوبة_الموضوع = max(1, min(5, float(موضوع.get("الصعوبة", مادة.get("الصعوبة", 3))))) / 5
    أهمية_الموضوع = max(1, min(5, float(موضوع.get("أهمية_الموضوع", موضوع.get("أولوية_AI", 3))))) / 5
    حجم_الموضوع = max(1, min(5, float(موضوع.get("حجم_المحتوى", 3)))) / 5

    الدرجة = (
        0.35 * استعجال_الاختبار
        + 0.25 * ضعف_الإتقان
        + 0.20 * صعوبة_الموضوع
        + 0.15 * أهمية_الموضوع
        + 0.05 * حجم_الموضوع
    )
    return round(max(0.0, min(1.0, الدرجة)), 3)


if الصفحة == "📊 لوحة التحكم":

    st.markdown("""
    <div class="hero-banner">
        <h1>👋 أهلاً بك في مساحتك الدراسية</h1>
        <p>نظّم موادك، تابع مستوى إتقانك، ودع الذكاء الاصطناعي يخطط لوقتك بذكاء.</p>
    </div>
    """, unsafe_allow_html=True)

    المواد = st.session_state["المواد"]
    عدد_المواد = len(المواد)
    عدد_الجلسات = len(st.session_state["الجدول"])
    متوسط_الإتقان = (
        sum(m["الإتقان"] for m in المواد) / عدد_المواد
        if عدد_المواد else 0
    )

    col1, col2, col3 = st.columns(3)

    with col1:
        st.markdown(f"""
        <div class="metric-card" style="border-right-color: #38bdf8;">
            <div class="metric-title">📚 المواد المسجلة</div>
            <div class="metric-value">{عدد_المواد}</div>
        </div>
        """, unsafe_allow_html=True)

    with col2:
        st.markdown(f"""
        <div class="metric-card" style="border-right-color: #34d399;">
            <div class="metric-title">📅 الجلسات المخططة</div>
            <div class="metric-value">{عدد_الجلسات}</div>
        </div>
        """, unsafe_allow_html=True)

    with col3:
        st.markdown(f"""
        <div class="metric-card" style="border-right-color: #fbbf24;">
            <div class="metric-title">🎯 متوسط الإتقان العام</div>
            <div class="metric-value">{متوسط_الإتقان:.0f}%</div>
        </div>
        """, unsafe_allow_html=True)

    st.markdown("<br>", unsafe_allow_html=True)

    c1, c2 = st.columns([1, 1.3], gap="large")

    with c1:
        st.subheader("📌 نظرة سريعة على المواد")
        if المواد:
            df = pd.DataFrame(المواد)
            st.dataframe(
                df,
                **عرض_كامل,
                hide_index=True,
                column_config={
                    "الإتقان": st.column_config.ProgressColumn(
                        "نسبة الإتقان",
                        format="%d%%",
                        min_value=0,
                        max_value=100,
                    ),
                    "الصعوبة": st.column_config.NumberColumn(
                        "الصعوبة",
                        format="%d ⭐"
                    )
                }
            )
        else:
            st.info("لم تتم إضافة مواد بعد. ابدأ بإضافتها من صفحة إدارة المواد.")

    with c2:
        st.subheader("🗓️ جدولك الدراسي القادم")
        if not st.session_state["الجدول"].empty:
            st.dataframe(
                st.session_state["الجدول"][["اليوم", "التاريخ", "المادة", "مدة الدراسة (دقيقة)", "الحالة"]],
                **عرض_كامل,
                hide_index=True
            )
        else:
            st.warning("لم يتم توليد جدولك الأسبوعي بعد. انتقل إلى صفحة 'الجدول الدراسي'.")


# ==================================
# 5. إدارة المواد الدراسية
# ==================================

elif الصفحة == "📚 إدارة المواد":

    st.title("📚 إدارة المواد والاختبارات")
    st.caption("أضف موادك وحدد مستوى صعوبتها وإتقانك لها ليقوم النظام بحساب الأولويات تلقائياً.")

    with st.expander("➕ إضافة مادة دراسية جديدة", expanded=True):
        with st.form("إضافة_مادة", border=False):
            col_a, col_b = st.columns(2)
            with col_a:
                اسم_المادة = st.text_input("اسم المادة", placeholder="مثال: الرياضيات المتقدمة، الفيزياء...")
                الصعوبة = st.slider("مستوى الصعوبة (1 سهل - 5 صعب جداً)", 1, 5, 3)
            with col_b:
                موعد_الاختبار = st.date_input(
                    "تاريخ الاختبار القادم",
                    value=date.today() + timedelta(days=7),
                    min_value=date.today()
                )
                الإتقان = st.slider("نسبة إتقانك الحالية للمادة (%)", 0, 100, 50)

            إضافة = st.form_submit_button("حفظ وإضافة المادة ✨", **عرض_كامل)

        if إضافة:
            اسم_نظيف = اسم_المادة.strip()
            if not اسم_نظيف:
                st.error("يرجى كتابة اسم المادة أولاً.")
            elif any(م["المادة"] == اسم_نظيف for م in st.session_state["المواد"]):
                st.error("هذه المادة مضافة مسبقًا. اختر اسمًا مختلفًا أو احذفها أولاً.")
            else:
                st.session_state["المواد"].append({
                    "المادة": اسم_نظيف,
                    "موعد الاختبار": موعد_الاختبار,
                    "الصعوبة": الصعوبة,
                    "الإتقان": الإتقان
                })
                حفظ("المواد")
                st.toast(f"تمت إضافة مادة {اسم_نظيف} بنجاح!", icon="✅")
                st.rerun()

    # إضافة مادة من ملف PDF يرفعه الطالب بنفسه
    st.divider()
    st.subheader("📄 إضافة مادة من ملف PDF")
    st.caption("ارفع ملف محاضرة أو ملزمة PDF؛ سيستخرج التطبيق النص ويضيفه كمصدر للمادة.")

    with st.form("إضافة_PDF_كمادة", clear_on_submit=False):
        اسم_مادة_PDF = st.text_input(
            "اسم المادة أو المحاضرة",
            placeholder="مثال: قواعد البيانات - الفصل الأول"
        )
        ملف_PDF = st.file_uploader(
            "اختر ملف PDF",
            type=["pdf"],
            help="يدعم النصوص العادية، ويستخدم OCR للصفحات المصورة إذا كان Tesseract مثبتاً مع اللغتين العربية والإنجليزية."
        )
        فرض_OCR_PDF = st.checkbox(
            "فرض OCR على جميع الصفحات (استخدمه إذا ظهر النص المستخرج مشوهاً)",
            value=False,
            help="مفيد للملفات التي تحتوي على نص رقمي لكنه مستخرج بترميز خاطئ. قد يستغرق وقتاً أطول."
        )
        col_pdf1, col_pdf2 = st.columns(2)
        with col_pdf1:
            موعد_PDF = st.date_input(
                "موعد الاختبار",
                value=date.today() + timedelta(days=7),
                min_value=date.today(),
                key="موعد_PDF"
            )
            صعوبة_PDF = st.slider(
                "صعوبة المادة", 1, 5, 3, key="صعوبة_PDF"
            )
        with col_pdf2:
            إتقان_PDF = st.slider(
                "مستوى الإتقان (%)", 0, 100, 30, key="إتقان_PDF"
            )
        حفظ_PDF = st.form_submit_button(
            "📥 استخراج محتوى PDF وإضافة المادة",
            **عرض_كامل
        )

    if حفظ_PDF:
        if not اسم_مادة_PDF.strip():
            st.error("اكتب اسم المادة أولاً.")
        elif ملف_PDF is None:
            st.error("اختر ملف PDF من جهازك أولاً.")
        else:
            try:
                # استخراج النص الرقمي أولاً، ثم تشغيل OCR تلقائياً للصفحات المصورة.
                شريط_التقدم = st.progress(0.0, text="جاري قراءة صفحات الملف...")
                محتوى_PDF, عدد_صفحات_PDF, عدد_صفحات_OCR, أخطاء_OCR = استخراج_محتوى_PDF(
                    ملف_PDF,
                    فرض_OCR=فرض_OCR_PDF,
                    تقدم=lambda نسبة: شريط_التقدم.progress(نسبة, text="جاري قراءة صفحات الملف...")
                )
                شريط_التقدم.empty()
                if أخطاء_OCR:
                    st.warning("تعذّر تشغيل OCR لبعض الصفحات، فاستُخدم النص الرقمي المتاح فقط. السبب: "
                               + " | ".join(أخطاء_OCR))

                if not محتوى_PDF:
                    st.warning(
                        "لم أستطع استخراج نص من الملف. يبدو أنه ممسوح ضوئياً كصور؛ "
                        "يلزم إضافة OCR للتعرف على النص العربي والإنجليزي."
                    )
                else:
                    # إذا كانت المادة موجودة نحدّث بياناتها بدلاً من إنشاء نسخة مكررة.
                    مادة_موجودة = next(
                        (m for m in st.session_state["المواد"] if m["المادة"] == اسم_مادة_PDF.strip()),
                        None
                    )
                    بيانات_المادة = {
                        "المادة": اسم_مادة_PDF.strip(),
                        "موعد الاختبار": موعد_PDF,
                        "الصعوبة": صعوبة_PDF,
                        "الإتقان": إتقان_PDF
                    }
                    if مادة_موجودة is None:
                        st.session_state["المواد"].append(بيانات_المادة)
                    else:
                        مادة_موجودة.update(بيانات_المادة)

                    st.session_state["ملفات_المواد"][اسم_مادة_PDF.strip()] = {
                        "اسم_الملف": ملف_PDF.name,
                        "النص": محتوى_PDF,
                        "عدد_الصفحات": عدد_صفحات_PDF
                    }
                    حفظ("المواد")
                    حفظ("ملفات_المواد")
                    st.success(
                        f"تمت إضافة المادة واستخراج النص من {عدد_صفحات_PDF} صفحة بنجاح."
                    )
                    st.info(
                        f"عدد الأحرف المستخرجة: {len(محتوى_PDF):,}. "
                        f"تمت معالجة {عدد_صفحات_OCR} صفحة باستخدام OCR من أصل {عدد_صفحات_PDF} صفحة. "
                        "حُفظ محتوى الملف على جهازك وأصبح جاهزاً للمدرّس الذكي."
                    )
            except Exception as خطأ:
                st.error(f"تعذر قراءة ملف PDF: {خطأ}")

    if st.session_state["ملفات_المواد"]:
        st.markdown("**ملفات PDF المضافة:**")
        for اسم, بيانات in st.session_state["ملفات_المواد"].items():
            with st.expander(f"📘 {اسم} — {بيانات['اسم_الملف']}"):
                st.caption(f"عدد الصفحات: {بيانات['عدد_الصفحات']}")
                st.caption("تدعم المعاينة النصوص العربية والإنجليزية والأكواد المختلطة. الصفحات المصورة تُعالج تلقائياً باستخدام OCR عند توفر Tesseract وبيانات اللغتين ara و eng.")
                نص_آمن = html.escape(بيانات["النص"][:12000])
                # عرض المعاينة داخل iframe مستقل حتى لا تظهر وسوم HTML كنص عادي.
                components.html(
                    f"""<!doctype html><html lang="ar"><head><meta charset="utf-8">
                    <style>
                    body {{ margin:0; background:transparent; color:#f1f5f9;
                           font-family:Tahoma, Arial, sans-serif; }}
                    .pdf-bidi-preview {{ direction:rtl; unicode-bidi:plaintext;
                        text-align:start; white-space:pre-wrap; overflow-wrap:anywhere;
                        line-height:2; background:#111827; border:1px solid #334155;
                        border-radius:12px; padding:16px; max-height:420px; overflow:auto; }}
                    </style></head><body>
                    <div class="pdf-bidi-preview" dir="auto">{نص_آمن}</div>
                    </body></html>""",
                    height=460,
                    scrolling=True
                )

    st.divider()
    st.subheader("🗂️ قائمة المواد المسجلة")

    if not st.session_state["المواد"]:
        st.info("قائمتك فارغة حالياً. أضف أول مادة من الأعلى!")
    else:
        cols = st.columns(3)
        for i, مادة in enumerate(st.session_state["المواد"]):
            with cols[i % 3]:
                with st.container(border=True):
                    if مادة["الصعوبة"] <= 2:
                        badge = '<span class="badge-easy">سهلة</span>'
                    elif مادة["الصعوبة"] == 3:
                        badge = '<span class="badge-med">متوسطة</span>'
                    else:
                        badge = '<span class="badge-hard">صعبة</span>'

                    الأيام_المتبقية = (مادة["موعد الاختبار"] - date.today()).days

                    st.markdown(f"### {html.escape(مادة['المادة'])} {badge}", unsafe_allow_html=True)
                    نص_الأيام = f"باقي {الأيام_المتبقية} يوم" if الأيام_المتبقية >= 0 else "انتهى الموعد"
                    st.write(f"📅 **الاختبار:** {مادة['موعد الاختبار']} *({نص_الأيام})*")
                    st.write(f"📈 **نسبة الإتقان:** {مادة['الإتقان']}%")
                    st.progress(مادة["الإتقان"] / 100)

                    if st.button("🗑️ حذف", key=f"حذف_{i}", **عرض_كامل):
                        اسم_محذوف = st.session_state["المواد"].pop(i)["المادة"]
                        st.session_state["ملفات_المواد"].pop(اسم_محذوف, None)
                        الجدول_الحالي = st.session_state["الجدول"]
                        if not الجدول_الحالي.empty:
                            st.session_state["الجدول"] = (
                                الجدول_الحالي[الجدول_الحالي["المادة"] != اسم_محذوف]
                                .reset_index(drop=True)
                            )
                        حفظ("المواد")
                        حفظ("ملفات_المواد")
                        حفظ("الجدول")
                        st.rerun()


elif الصفحة == "📅 الجدول الدراسي":

    st.title("📅 الجدول الدراسي الذكي")
    st.caption("توزيع أولي تكيفي يعتمد على موعد الاختبار وصعوبة المادة ومستوى الإتقان، مع إمكانية تعديل الجدول يدوياً.")

    المواد = st.session_state["المواد"]

    if not المواد:
        st.warning("⚠️ يرجى إضافة موادك الدراسية أولاً من صفحة 'إدارة المواد'.")
    else:
        إجمالي_الدقائق = الساعات_اليومية * 60
        st.info(f"الوقت المتاح يومياً: {إجمالي_الدقائق} دقيقة. سيحاول النظام توزيع هذا الوقت على المواد ذات الأولوية الأعلى.")

        col_btn, col_info = st.columns([1, 2])
        with col_btn:
            توليد = st.button("✨ توليد / إعادة تخطيط الأسبوع", **عرض_كامل)
        with col_info:
            st.caption("إعادة التخطيط تنشئ خطة جديدة وفق بيانات المواد الحالية. أكمل حالة الجلسات لمتابعة الأداء.")

        قائمة_الأولويات = حساب_أولويات_المواد(المواد) if توليد else []
        if توليد and not قائمة_الأولويات:
            st.warning("جميع المواد المسجلة انتهت مواعيد اختباراتها. حدّث المواعيد أو أضف مواد جديدة.")
        elif توليد:
            ترجمة_الأيام = {
                "Saturday": "السبت", "Sunday": "الأحد", "Monday": "الاثنين",
                "Tuesday": "الثلاثاء", "Wednesday": "الأربعاء", "Thursday": "الخميس", "Friday": "الجمعة"
            }

            جلسات = []
            for رقم_اليوم in range(7):
                تاريخ_الجلسة = date.today() + timedelta(days=رقم_اليوم)
                حصص_اليوم = توزيع_دقائق_اليوم(
                    قائمة_الأولويات, إجمالي_الدقائق, رقم_اليوم
                )
                اسم_اليوم = ترجمة_الأيام.get(
                    تاريخ_الجلسة.strftime("%A"),
                    تاريخ_الجلسة.strftime("%A")
                )

                for حصة in حصص_اليوم:
                    بيانات_المادة = next(
                        x for x in قائمة_الأولويات
                        if x["المادة"] == حصة["المادة"]
                    )
                    if بيانات_المادة["ضعف الإتقان"] >= 0.60:
                        نوع_الجلسة = "مراجعة تأسيسية"
                    elif بيانات_المادة["ضعف الإتقان"] >= 0.30:
                        نوع_الجلسة = "مذاكرة مركزة"
                    else:
                        نوع_الجلسة = "مراجعة وحل أسئلة"

                    جلسات.append({
                        "اليوم": اسم_اليوم,
                        "التاريخ": تاريخ_الجلسة,
                        "المادة": حصة["المادة"],
                        "مدة الدراسة (دقيقة)": حصة["الدقائق"],
                        "نوع الجلسة": نوع_الجلسة,
                        "الأولوية": round(بيانات_المادة["درجة الأولوية"], 3),
                        "الحالة": "⏳ قيد الانتظار"
                    })

            st.session_state["الجدول"] = pd.DataFrame(جلسات)
            حفظ("الجدول")
            st.toast("تم إنشاء الجدول الأسبوعي وتوزيع وقت الدراسة حسب الأولويات!", icon="🎉")
            st.rerun()

        if not st.session_state["الجدول"].empty:
            st.markdown("### 📝 جدولك التفاعلي (يمكنك تعديل المدة والنوع والحالة)")

            الجدول_المعدل = st.data_editor(
                st.session_state["الجدول"],
                **عرض_كامل,
                hide_index=True,
                num_rows="fixed",
                disabled=["اليوم", "التاريخ", "المادة", "الأولوية"],
                column_config={
                    "الحالة": st.column_config.SelectboxColumn(
                        "حالة الإنجاز",
                        options=["⏳ قيد الانتظار", "🔥 جاري التنفيذ", "✅ مكتملة"],
                        required=True
                    ),
                    "نوع الجلسة": st.column_config.SelectboxColumn(
                        "نوع الجلسة",
                        options=["مراجعة تأسيسية", "مذاكرة مركزة", "مراجعة وحل أسئلة", "حل نماذج اختبارات"],
                        required=True
                    ),
                    "مدة الدراسة (دقيقة)": st.column_config.NumberColumn(
                        "مدة الدراسة (دقيقة)", min_value=5, max_value=720, step=5
                    )
                }
            )

            if st.button("💾 حفظ تعديلات الجدول", **عرض_كامل):
                st.session_state["الجدول"] = الجدول_المعدل
                حفظ("الجدول")
                st.success("تم حفظ التعديلات.")

            مكتملة = int((الجدول_المعدل["الحالة"] == "✅ مكتملة").sum())
            إجمالي_الجلسات = len(الجدول_المعدل)
            نسبة_الإنجاز = مكتملة / إجمالي_الجلسات if إجمالي_الجلسات else 0
            st.metric("نسبة إكمال جلسات الأسبوع", f"{نسبة_الإنجاز:.0%}")
            st.progress(نسبة_الإنجاز)

            st.caption("ملاحظة: هذه خوارزمية جدولة قائمة على قواعد وأوزان مبدئية وليست نموذج تعلم آلي مدرّباً. سنضيف إعادة التخطيط اعتماداً على الإنجاز الفعلي في المرحلة التالية.")


# ==================================
# 7. المدرس الذكي المرتبط بمحتوى المحاضرات
# ==================================

elif الصفحة == "🤖 المدرس الذكي":

    st.title("🤖 المدرس الذكي")
    st.caption("اسأل عن محاضراتك، واحصل على شرح وتلخيص وأسئلة تدريبية مستندة إلى ملفاتك باستخدام Gemini API.")

    ملفات = st.session_state.get("ملفات_المواد", {})
    if not ملفات:
        st.warning("لم تُضف أي محاضرة بعد. انتقل إلى إدارة المواد وارفع ملف PDF أولاً.")
    else:
        أسماء_المواد = list(ملفات.keys())
        اسم_المصدر = st.selectbox("اختر المحاضرة التي تريد الدراسة منها", أسماء_المواد)
        بيانات_المصدر = ملفات[اسم_المصدر]
        st.info(f"المصدر الحالي: {بيانات_المصدر['اسم_الملف']} — {بيانات_المصدر['عدد_الصفحات']} صفحة")

        with st.expander("⚙️ إعداد المدرّس الذكي: Gemini API", expanded=False):
            st.markdown("هذه نسخة الاستضافة السحابية وتستخدم Gemini فقط. لا تحتاج إلى تثبيت Ollama على خادم الموقع.")
            st.text_input(
                "نموذج Gemini",
                value=st.session_state.get("نموذج_Gemini", "gemini-2.5-flash"),
                key="نموذج_Gemini"
            )
            if _مفتاح_Gemini_للنشر():
                st.success("مفتاح Gemini مضبوط على الخادم.")
            else:
                st.warning("لم يُضبط مفتاح Gemini بعد. أضف GEMINI_API_KEY في إعدادات Secrets الخاصة بالاستضافة.")
            if st.button("اختبار اتصال Gemini"):
                test, provider = _طلب_نموذج_AI(
                    [{"role": "user", "content": "Reply with OK only."}],
                    المهمة="اختبار اتصال", حرارة=0, حد_المخرجات=8, مهلة=30,
                    مزود_محدد="Gemini"
                )
                if test:
                    st.success("اتصال Gemini ناجح.")
                else:
                    st.error("فشل اختبار Gemini: " + str(provider))
            st.caption("مفتاح API يُقرأ من إعدادات الخادم فقط ولا يظهر في واجهة المستخدم أو يُحفظ في قاعدة بيانات الدراسة.")
        # تمييز المحادثة حسب المحاضرة المختارة حتى لا تختلط سياقات الملفات.
        if st.session_state.get("_مصدر_محادثة_حالي") != اسم_المصدر:
            st.session_state["_مصدر_محادثة_حالي"] = اسم_المصدر
            st.session_state["المحادثة"] = [
                {"role": "assistant", "content": f"مرحباً! أنا مدرسك الذكي. قرأت المحاضرة **{اسم_المصدر}**. اسألني عن أي فكرة، أو اطلب مثالاً أو اختباراً قصيراً."}
            ]
            حفظ("المحادثة")

        if "المحادثة" not in st.session_state or not st.session_state["المحادثة"]:
            st.session_state["المحادثة"] = [
                {"role": "assistant", "content": "مرحباً! كيف أستطيع مساعدتك في هذه المحاضرة؟"}
            ]

        st.markdown("### 💬 محادثتك مع المدرس")
        st.caption("يمكنك طرح أسئلة متابعة طبيعية مثل: «لم أفهم النقطة الثانية»، «أعطني مثالاً آخر»، أو «اختبرني فيما سبق».")

        with st.expander("⚙️ تفضيلات جلسة الدراسة", expanded=False):
            نمط_المساعدة = st.selectbox(
                "أسلوب الإجابة الافتراضي",
                ["شرح", "سؤال وجواب", "تلخيص", "اختبار"],
                index=0,
                key="نمط_محادثة_المدرس"
            )
            عمق_الشرح = st.select_slider(
                "مستوى التفصيل",
                options=["مختصر", "متوازن", "مفصل"],
                value="متوازن",
                key="عمق_شرح_المدرس"
            )
            استخدام_السياق = st.checkbox(
                "الاستفادة من سياق المحادثة السابقة",
                value=True,
                key="تذكر_سياق_المدرس"
            )

        # اقتراحات سريعة قابلة للإرسال كرسائل طبيعية.
        st.markdown("**ابدأ بسؤال سريع:**")
        اقتراحات = [
            "اشرح الفكرة الأساسية في هذه المحاضرة ببساطة",
            "أعطني مثالاً عملياً خطوة بخطوة",
            "ما أهم المصطلحات التي يجب أن أحفظها؟",
            "اختبر فهمي بخمسة أسئلة دون إظهار الإجابات"
        ]
        أزرار_الاقتراحات = st.columns(2)
        سؤال_مقترح = None
        for i, اقتراح in enumerate(اقتراحات):
            with أزرار_الاقتراحات[i % 2]:
                if st.button(اقتراح, key=f"اقتراح_مدرس_{i}", use_container_width=True):
                    سؤال_مقترح = اقتراح

        # أدوات إدارة المحادثة.
        عمود_تنزيل, عمود_مسح = st.columns([3, 1])
        with عمود_تنزيل:
            نص_المحادثة = "\n\n".join(
                ("الطالب: " if m.get("role") == "user" else "المدرس: ") + m.get("content", "")
                for m in st.session_state["المحادثة"]
            )
            st.download_button(
                "⬇️ تنزيل المحادثة",
                data=نص_المحادثة,
                file_name="محادثة_المدرس_الذكي.txt",
                mime="text/plain",
                use_container_width=True
            )
        with عمود_مسح:
            if st.button("🧹 محادثة جديدة", use_container_width=True):
                st.session_state["المحادثة"] = [
                    {"role": "assistant", "content": f"بدأنا محادثة جديدة حول **{اسم_المصدر}**. ما الذي تريد فهمه؟"}
                ]
                حفظ("المحادثة")
                st.rerun()

        chat_container = st.container(height=500, border=True)
        with chat_container:
            for رقم_رسالة, رسالة in enumerate(st.session_state["المحادثة"]):
                avatar = "🎓" if رسالة["role"] == "assistant" else "🧑‍🎓"
                with st.chat_message(رسالة["role"], avatar=avatar):
                    st.markdown(رسالة["content"])
                    if رسالة["role"] == "assistant" and رسالة.get("provider"):
                        st.caption(f"المحرك: {رسالة['provider']}")
                    if رسالة["role"] == "assistant" and رسالة.get("sources"):
                        with st.expander("📚 المصادر من المحاضرة"):
                            for رقم, مصدر in enumerate(رسالة["sources"], 1):
                                جزء, درجة, صفحة_المصدر = مصدر
                                عنوان_صفحة = f" — الصفحة {صفحة_المصدر}" if صفحة_المصدر else ""
                                st.markdown(f"**المقطع {رقم}{عنوان_صفحة}**")
                                st.write(جزء[:900] + ("…" if len(جزء) > 900 else ""))

        # إعادة آخر إجابة دون مطالبة الطالب بكتابة السؤال من جديد.
        if st.button("🔁 إعادة توليد آخر إجابة", key="إعادة_توليد_المدرس"):
            آخر_سؤال = next(
                (m.get("content", "") for m in reversed(st.session_state["المحادثة"]) if m.get("role") == "user"),
                ""
            )
            if آخر_سؤال:
                st.session_state["_طلب_إعادة_توليد_المدرس"] = آخر_سؤال
                st.rerun()

        سؤال_الطالب = st.chat_input(
            "اكتب رسالتك… يمكنك متابعة الحديث أو السؤال عن صفحة/مصطلح محدد"
        )
        if سؤال_مقترح:
            سؤال_الطالب = سؤال_مقترح
        if st.session_state.get("_طلب_إعادة_توليد_المدرس"):
            سؤال_الطالب = st.session_state.pop("_طلب_إعادة_توليد_المدرس")

        if سؤال_الطالب:
            سجل_قبل_السؤال = list(st.session_state["المحادثة"])
            st.session_state["المحادثة"].append({"role": "user", "content": سؤال_الطالب})
            with st.spinner("🎓 المدرس يراجع المحاضرة وسياق حديثكما ويجهز الإجابة..."):
                اسم_النموذج = st.session_state.get("اسم_نموذج_Ollama", "qwen2.5:1.5b")
                سجل_السياق = سجل_قبل_السؤال if استخدام_السياق else []
                # زيادة التفصيل بتوجيه صريح دون تغيير شكل واجهة المزود.
                سؤال_موجه = سؤال_الطالب + {
                    "مختصر": "\n\nقدّم إجابة مركزة ومباشرة.",
                    "متوازن": "\n\nوازن بين الوضوح والتفصيل مع مثال عند الحاجة.",
                    "مفصل": "\n\nقدّم شرحاً مفصلاً خطوة بخطوة، مع مثال وتوضيح المصطلحات."
                }[عمق_الشرح]
                رد_المدرس, مصادر_مسترجعة = توليد_رد_المدرس(
                    سؤال_موجه,
                    بيانات_المصدر.get("النص", ""),
                    اسم_النموذج,
                    نمط=نمط_المساعدة,
                    سجل=سجل_السياق
                )
            المحرك_المستخدم = ""
            مطابقة_محرك = re.search(r"_المحرك المستخدم:\s*([^_]+)_", رد_المدرس)
            if مطابقة_محرك:
                المحرك_المستخدم = مطابقة_محرك.group(1).strip()
                رد_المدرس = re.sub(r"\n\n_المحرك المستخدم:.*?_", "", رد_المدرس).strip()
            st.session_state["المحادثة"].append({
                "role": "assistant",
                "content": رد_المدرس,
                "provider": المحرك_المستخدم,
                "sources": مصادر_مسترجعة
            })
            حفظ("المحادثة")
            st.rerun()


# ==================================
# 8. المخطط الدراسي الذكي المعتمد على تحليل PDF
# ==================================

elif الصفحة == "🧠 المخطط الدراسي الذكي":

    st.title("🧠 المخطط الدراسي الذكي")
    st.caption("يحلل محتوى المحاضرات باستخدام Ollama، يستخرج الموضوعات، يقدّر وقتها، ويرتبها حسب الأولوية.")

    ملفات_التخطيط = st.session_state.get("ملفات_المواد", {})
    if not ملفات_التخطيط:
        st.warning("أضف محاضرة PDF أولاً من صفحة إدارة المواد حتى يتمكن المخطط من تحليل محتواها.")
    else:
        أسماء_ملفات_التخطيط = list(ملفات_التخطيط.keys())
        اسم_مادة_التخطيط = st.selectbox(
            "اختر المادة / المحاضرة المراد تحليلها",
            أسماء_ملفات_التخطيط,
            key="اختيار_مادة_المخطط"
        )
        بيانات_ملف_التخطيط = ملفات_التخطيط[اسم_مادة_التخطيط]
        تحليلات = st.session_state.get("تحليلات_المخطط", {})
        مادة_مرتبطة = next(
            (م for م in st.session_state["المواد"] if م["المادة"] == اسم_مادة_التخطيط),
            {"موعد الاختبار": date.today() + timedelta(days=7), "الصعوبة": 3, "الإتقان": 50}
        )
        st.info(
            f"الملف: {بيانات_ملف_التخطيط.get('اسم_الملف', 'PDF')} | "
            f"عدد الصفحات: {بيانات_ملف_التخطيط.get('عدد_الصفحات', 'غير محدد')} | "
            f"حجم النص المستخرج: {len(بيانات_ملف_التخطيط.get('النص', '')):,} حرف"
        )

        col_a, col_b = st.columns([1, 2])
        with col_a:
            if st.button("🔍 تحليل المحاضرة واستخراج الموضوعات", **عرض_كامل):
                with st.spinner("يحلل Ollama محتوى المحاضرة ويستخرج الموضوعات..."):
                    اسم_النموذج_للتخطيط = st.session_state.get("اسم_نموذج_Ollama", "qwen2.5:1.5b")
                    موضوعات_جديدة, خطأ_تحليل = تحليل_محاضرة_للتخطيط(
                        اسم_مادة_التخطيط,
                        بيانات_ملف_التخطيط.get("النص", ""),
                        اسم_النموذج_للتخطيط
                    )
                if خطأ_تحليل:
                    st.error(خطأ_تحليل)
                else:
                    تحليلات[اسم_مادة_التخطيط] = موضوعات_جديدة
                    st.session_state["تحليلات_المخطط"] = تحليلات
                    حفظ("تحليلات_المخطط")
                    st.success(f"تم استخراج {len(موضوعات_جديدة)} موضوعاً من المحاضرة وحفظ التحليل.")
                    st.rerun()
        with col_b:
            st.caption("يستخدم التحليل نموذج Ollama المحلي المحدد في إعدادات المدرس الذكي. لا يحتاج إلى Hugging Face أو اتصال بخدمة ذكاء اصطناعي مدفوعة.")

        موضوعات_المادة = تحليلات.get(اسم_مادة_التخطيط, [])
        if موضوعات_المادة:
            st.divider()
            st.subheader("📌 الموضوعات المستخرجة وتقدير الدراسة")
            صفوف_عرض = []
            for موضوع in موضوعات_المادة:
                صفوف_عرض.append({
                    "الموضوع": موضوع["الموضوع"],
                    "الصعوبة (1-5)": موضوع.get("الصعوبة", 3),
                    "حجم المحتوى (1-5)": موضوع.get("حجم_المحتوى", 3),
                    "التعقيد (1-5)": موضوع.get("التعقيد_المفاهيمي", 3),
                    "أهمية الموضوع (1-5)": موضوع.get("أهمية_الموضوع", موضوع.get("أولوية_AI", 3)),
                    "الأولوية AI (1-5)": موضوع.get("أولوية_AI", 3),
                    "وقت الدراسة المقدر (دقيقة)": موضوع.get("الدقائق_المقدرة", 40),
                    "الحالة": موضوع.get("الحالة", "⏳ لم يبدأ")
                })
            for صف_عرض, موضوع in zip(صفوف_عرض, موضوعات_المادة):
                صف_عرض["درجة الأولوية المحسوبة (0-1)"] = حساب_أولوية_الموضوع(موضوع, مادة_مرتبطة)
            st.dataframe(pd.DataFrame(صفوف_عرض), **عرض_كامل, hide_index=True)

            with st.expander("📖 تفاصيل الموضوعات"):
                for رقم, موضوع in enumerate(موضوعات_المادة, start=1):
                    st.markdown(f"**{رقم}. {موضوع['الموضوع']}**")
                    st.write(موضوع.get("الملخص", "لا يتوفر ملخص لهذا الموضوع."))
                    st.caption(
                        f"الصعوبة: {موضوع.get('الصعوبة', 3)}/5 | "
                        f"الوقت المقدر: {موضوع.get('الدقائق_المقدرة', 40)} دقيقة"
                    )

            st.divider()
            st.subheader("🗓️ إنشاء خطة دراسة من الموضوعات")
            st.caption("تُحسب الأولوية من قرب موعد الاختبار، وضعف الإتقان، وصعوبة الموضوع، وحجمه، وأهميته. الدرجة من 0 إلى 1؛ الأعلى يُدرس أولاً.")
            قائمة_مرتبة = sorted(
                موضوعات_المادة,
                key=lambda م: حساب_أولوية_الموضوع(م, مادة_مرتبطة),
                reverse=True
            )
            for م in قائمة_مرتبة:
                م["درجة_الأولوية_المحسوبة"] = حساب_أولوية_الموضوع(م, مادة_مرتبطة)

            if st.button("✨ إنشاء خطة يومية للأيام السبعة القادمة", **عرض_كامل):
                دقائق_اليوم = int(الساعات_اليومية * 60)
                خطة_موضوعات = []
                تاريخ_بداية = date.today()
                المتبقية = {م["الموضوع"]: int(م.get("الدقائق_المقدرة", 40)) for م in قائمة_مرتبة}
                for رقم_يوم in range(7):
                    اليوم = تاريخ_بداية + timedelta(days=رقم_يوم)
                    ميزانية = دقائق_اليوم
                    for موضوع in قائمة_مرتبة:
                        if ميزانية < 15:
                            break
                        if المتبقية[موضوع["الموضوع"]] <= 0:
                            continue
                        حصة = min(ميزانية, المتبقية[موضوع["الموضوع"]], 60)
                        if حصة < 15 and خطة_موضوعات:
                            continue
                        خطة_موضوعات.append({
                            "التاريخ": اليوم,
                            "الموضوع": موضوع["الموضوع"],
                            "المادة": اسم_مادة_التخطيط,
                            "المدة (دقيقة)": int(حصة),
                            "الأولوية": موضوع["درجة_الأولوية_المحسوبة"],
                            "الحالة": "⏳ لم يبدأ"
                        })
                        المتبقية[موضوع["الموضوع"]] -= int(حصة)
                        ميزانية -= int(حصة)
                df_خطة = pd.DataFrame(خطة_موضوعات)
                if df_خطة.empty:
                    st.warning("لم يتم إنشاء جلسات. تحقق من تقديرات وقت الموضوعات.")
                else:
                    st.session_state["خطة_الموضوعات"] = df_خطة
                    حفظ("خطة_الموضوعات")
                    st.success("تم إنشاء خطة الموضوعات للأيام السبعة القادمة.")
                    st.rerun()

            # تحميل الخطة من الحالة المحفوظة عند وجودها
            if "خطة_الموضوعات" in st.session_state and isinstance(st.session_state["خطة_الموضوعات"], pd.DataFrame):
                df_خطة_حالية = st.session_state["خطة_الموضوعات"]
                if not df_خطة_حالية.empty:
                    st.markdown("### 📅 جدول جلسات الموضوعات")
                    df_معدل = st.data_editor(
                        df_خطة_حالية,
                        **عرض_كامل,
                        hide_index=True,
                        num_rows="fixed",
                        disabled=["التاريخ", "الموضوع", "المادة", "الأولوية"],
                        column_config={
                            "الحالة": st.column_config.SelectboxColumn(
                                "حالة الجلسة",
                                options=["⏳ لم يبدأ", "🔥 قيد التنفيذ", "✅ مكتملة"],
                                required=True
                            ),
                            "المدة (دقيقة)": st.column_config.NumberColumn(
                                "المدة (دقيقة)", min_value=5, max_value=240, step=5
                            )
                        }
                    )
                    if st.button("💾 حفظ تقدم الخطة", **عرض_كامل):
                        st.session_state["خطة_الموضوعات"] = df_معدل
                        حفظ("خطة_الموضوعات")
                        st.success("تم حفظ تقدمك في خطة الموضوعات.")
                    عدد_جلسات_مكتملة = int((df_معدل["الحالة"] == "✅ مكتملة").sum())
                    نسبة_التقدم = عدد_جلسات_مكتملة / len(df_معدل) if len(df_معدل) else 0
                    st.metric("إنجاز خطة الموضوعات", f"{نسبة_التقدم:.0%}")
                    st.progress(نسبة_التقدم)
        else:
            st.info("لم تُحلّل هذه المحاضرة بعد. اضغط زر تحليل المحاضرة لاستخراج الموضوعات وبناء الخطة.")

# ==================================
# 9. الاختبارات الذكية من محتوى المحاضرات
# ==================================

elif الصفحة == "📝 الاختبارات الذكية":
    st.title("📝 الاختبارات الذكية")
    st.caption("اختبارات اختيار من متعدد ينشئها Ollama من محتوى محاضرات PDF المضافة إلى التطبيق.")
    ملفات_الاختبار = st.session_state.get("ملفات_المواد", {})
    if not ملفات_الاختبار:
        st.warning("أضف محاضرة PDF أولاً من صفحة إدارة المواد.")
    else:
        أسماء_المحاضرات = list(ملفات_الاختبار.keys())
        مادة_الاختبار = st.selectbox("اختر المحاضرة", أسماء_المحاضرات, key="مصدر_الاختبار")
        نص_الاختبار = ملفات_الاختبار[مادة_الاختبار].get("النص", "")
        col1,col2=st.columns(2)
        with col1:
            عدد_الأسئلة=st.selectbox("عدد الأسئلة",[3,5,8,10],index=1)
        with col2:
            مستوى_الاختبار=st.selectbox("مستوى الصعوبة",["سهل","متوسط","متقدم"],index=1)
        st.caption(f"سيعتمد الاختبار على {len(نص_الاختبار):,} حرفاً مستخرجاً من المحاضرة المختارة.")
        if st.button("✨ أنشئ اختباراً من المحاضرة",**عرض_كامل):
            with st.spinner("يقرأ Ollama المحاضرة ويجهز الأسئلة..."):
                نموذج=st.session_state.get("اسم_نموذج_Ollama","qwen2.5:1.5b")
                اختبار,خطأ=توليد_اختبار_من_المحاضرة(مادة_الاختبار,نص_الاختبار,نموذج,عدد_الأسئلة,مستوى_الاختبار)
            if خطأ:
                st.error(خطأ)
            else:
                st.session_state["الاختبارات"][مادة_الاختبار]=اختبار
                حفظ("الاختبارات")
                st.success(f"تم إنشاء {len(اختبار['questions'])} أسئلة وحفظ الاختبار.")
                st.rerun()

        اختبار_حالي=st.session_state.get("الاختبارات",{}).get(مادة_الاختبار)
        if اختبار_حالي:
            st.divider()
            st.subheader(f"اختبار: {اختبار_حالي['subject']}")
            st.caption("أجب عن جميع الأسئلة ثم اضغط تصحيح الاختبار. لن تظهر الإجابات الصحيحة قبل التسليم.")
            if not اختبار_حالي.get("submitted",False):
                with st.form("نموذج_الإجابة_على_الاختبار"):
                    إجابات={}
                    for i,q in enumerate(اختبار_حالي["questions"]):
                        st.markdown(f"**السؤال {i+1}: {q['question']}**")
                        إجابات[str(i)]=st.radio("اختر إجابتك",q["options"],index=None,
                            key=f"إجابة_اختبار_{مادة_الاختبار}_{i}",label_visibility="collapsed")
                        st.divider()
                    تسليم=st.form_submit_button("✅ تصحيح الاختبار",**عرض_كامل)
                if تسليم:
                    غير_مجاب=[i+1 for i,v in إجابات.items() if v is None]
                    if غير_مجاب:
                        st.warning("أجب عن جميع الأسئلة أولاً. الأسئلة غير المجابة: "+", ".join(map(str,غير_مجاب)))
                    else:
                        for i,q in enumerate(اختبار_حالي["questions"]):
                            إجابة_مختارة=إجابات[str(i)]
                            q["selected"]=إجابة_مختارة
                            q["is_correct"]=(إجابة_مختارة==q["options"][q["answer"]])
                        صحيح=sum(1 for q in اختبار_حالي["questions"] if q["is_correct"])
                        اختبار_حالي["answers"]=إجابات
                        اختبار_حالي["score"]=round(100*صحيح/len(اختبار_حالي["questions"]))
                        الدرجة = اختبار_حالي["score"]
                        اختبار_حالي["submitted"]=True
                        اختبار_حالي["completed_at"]=datetime.now().strftime("%Y-%m-%d %H:%M")
                        # دمج نتيجة الاختبار مع مستوى إتقان المادة لتؤثر في أولوية خطة الدراسة.
                        for مادة_محفوظة in st.session_state.get("المواد", []):
                            if مادة_محفوظة.get("المادة") == مادة_الاختبار:
                                الإتقان_السابق = max(0, min(100, int(مادة_محفوظة.get("الإتقان", 50))))
                                مادة_محفوظة["الإتقان"] = round((الإتقان_السابق + الدرجة) / 2)
                                مادة_محفوظة["آخر_نتيجة_اختبار"] = الدرجة
                                break
                        حفظ("المواد")
                        حفظ("الاختبارات")
                        st.rerun()
            else:
                صحيح=sum(1 for q in اختبار_حالي["questions"] if q.get("is_correct"))
                الإجمالي=len(اختبار_حالي["questions"])
                الدرجة=اختبار_حالي.get("score",0)
                st.metric("نتيجتك",f"{الدرجة}%",f"{صحيح} من {الإجمالي} إجابات صحيحة")
                st.progress(الدرجة/100)
                if الدرجة>=80:
                    st.success("أحسنت! مستوى فهمك جيد جداً. استمر بالمراجعة.")
                elif الدرجة>=50:
                    st.info("نتيجة جيدة كبداية. راجع الأسئلة التي أخطأت فيها.")
                else:
                    st.warning("تحتاج إلى مراجعة المحاضرة والتركيز على الموضوعات التي أخطأت فيها.")
                st.subheader("مراجعة الإجابات والشروحات")
                for i,q in enumerate(اختبار_حالي["questions"]):
                    st.markdown(f"**السؤال {i+1}: {q['question']}**")
                    if q.get("is_correct"):
                        st.success("إجابتك صحيحة: "+q["options"][q["answer"]])
                    else:
                        st.error("إجابتك: "+str(q.get("selected","غير محددة")))
                        st.info("الإجابة الصحيحة: "+q["options"][q["answer"]])
                    if q.get("explanation"):
                        st.write("التفسير: "+q["explanation"])
                    if q.get("source_quote"):
                        st.caption("من المحاضرة: "+q["source_quote"])
                    st.caption("الموضوع: "+q.get("topic",مادة_الاختبار))
                    st.divider()
                if st.button("🔄 إعادة اختبار هذه المحاضرة",**عرض_كامل):
                    st.session_state["الاختبارات"].pop(مادة_الاختبار,None)
                    حفظ("الاختبارات")
                    st.rerun()

    # سجل موجز لآخر نتائج الاختبارات المحفوظة
    نتائج=[(اسم,قيمة) for اسم,قيمة in st.session_state.get("الاختبارات",{}).items() if قيمة.get("submitted")]
    if نتائج:
        st.divider()
        st.subheader("📊 سجل نتائجك")
        st.dataframe(pd.DataFrame([{"المادة":اسم,"النتيجة":f"{قيمة.get('score',0)}%","تاريخ الاختبار":قيمة.get("completed_at","")} for اسم,قيمة in نتائج]),**عرض_كامل,hide_index=True)

