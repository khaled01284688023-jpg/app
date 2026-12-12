# بوت تيليجرام لحذف الموسيقى والإيقاع — نشر على Render فقط (مجاني)

مشروع واحد بسيط يُرفع مباشرة على **Render (الخطة المجانية)** بدون الحاجة لإنشاء أو إدارة أي سيرفر ثانٍ.

يعمل البوت بخفة على Render (أقل من 90 MB RAM) ويتصل تلقائياً بمحرك ذكاء اصطناعي مجاني عام على GPU (`r3gm/Audio_separator`) لعزل الصوت البشري وحذف الموسيقى والإيقاع خلال ثوانٍ.

---

## خطوات النشر على Render (3 خطوات فقط)

### 1. احصل على توكن البوت
افتح [@BotFather](https://t.me/BotFather) في تيليجرام ← أرسل `/newbot` ← انسخ الـ **Token**.

### 2. ارفع هذا المجلد إلى GitHub
ارفع محتويات هذا المجلد (`main.py`, `requirements.txt`, `render.yaml`) إلى مستودع GitHub.

### 3. انشره على Render
1. افتح [dashboard.render.com](https://dashboard.render.com) واضغط **New +** ← **Web Service**.
2. اختر مستودع GitHub الخاص بك.
3. تأكد من الإعدادات:
   - **Runtime:** `Python 3`
   - **Instance Type:** `Free`
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `uvicorn main:web_app --host 0.0.0.0 --port $PORT --workers 1`
4. في قسم **Environment Variables** أضف متغيراً واحداً فقط:
   - `TELEGRAM_BOT_TOKEN` = توكن البوت من BotFather
5. اضغط **Create Web Service** وانتظر دقيقة واحدة حتى يصبح **Live**، ثم أرسل `/start` وأي ملف صوتي (MP3, WAV, M4A) لبوتك!

---

## ملاحظات سريعة
- **متغير اختياري (`HF_TOKEN`):** لا تحتاجه للبدء، لكن إذا لاحظت رسالة عن الحد اليومي المجاني عند الاستخدام المكثف، يمكنك إضافة `HF_TOKEN` مجاني من [huggingface.co/settings/tokens](https://huggingface.co/settings/tokens) في إعدادات Render.
- **التشغيل المحلي (اختياري):**
  ```bash
  pip install -r requirements.txt
  cp .env.example .env   # ضع TELEGRAM_BOT_TOKEN داخله
  python main.py
  ```
