#!/bin/bash
# تشغيل app.py كـ Worker واحد فقط مع منع فتح نسختين
gunicorn app:app --workers 1 --threads 4 --bind 0.0.0.0:${PORT:-5000} &
APP_PID=$!

# تشغيل البوت مع إعادة توجيه الإخراج
python bot.py

# إذا توقف البوت، يتم إيقاف app.py أيضاً
kill $APP_PID 2>/dev/null || true
