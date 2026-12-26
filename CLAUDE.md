# Explain Converter plugin — دليل العمل على المستودع

## ما هو
- plugin لـ Claude يحوّل مشاريع Explain Everything إلى MP4 من المحادثة، بتشغيل **محرك تطبيق Explain Converter المثبّت** على الجهاز نفسه. صاحبه زاهر القبلاوي، للاستخدام الداخلي في علا فقط. المستودع عام (قرار زاهر 20 ديسمبر 2026) ليثبّته الموظفون دون صلاحية GitHub؛ لا يوضع فيه المحرك ولا الخطوط ولا الدروس ولا أي أسرار.
- التطبيق نفسه ومحركه في المستودع `zaheralkablawi/explain-converter` (له CLAUDE.md خاص). هذا المستودع **لا يحتوي المحرك ولا يعدّله**.
- يعمل في Claude Code وفي Cowork على جهاز المستخدم فقط (خادم MCP محلي). لا يعمل في محادثات الويب والجوال.

## قاعدة ثابتة
- **لا شيء هنا يؤثر على جودة التصدير أو سرعته.** أمر التحويل مطابق حرفياً لـ `convert_args` في التطبيق (`src/app/ecgui/core/engine.py`): `convert <ملف> -o <فيديو> -r <دقة> --events --mode <سرعة> --encoder <مرمّز> --quality <جودة>|custom --crf --preset [-s شرائح] --fonts-dir <خطوط التطبيق> [--fonts-dir خطوط إضافية]`، وبالأولوية العادية مثل التطبيق. التحليل والمصغّرات بـ `nice -n 10` مثل التطبيق.
- إذا تغيّر `convert_args` أو `inspect_args` أو مكان الخطوط في التطبيق، يُحدَّث `server/ec_mcp.py` ليطابقه.
- الإعدادات الافتراضية (الدقة، الجودة، السرعة، المرمّز، الجودة المخصصة، الخطوط الإضافية) تُقرأ من إعدادات التطبيق المحفوظة (`~/Library/Application Support/ExplainConverter/gui/state.json`).

## الملفات
```
.claude-plugin/marketplace.json          السوق uula-tools (يضاف بـ zaheralkablawi/explain-converter-plugin)
plugins/explain-converter/
  .claude-plugin/plugin.json             الاسم explain-converter (لا يتغير أبداً)، رفع version مع كل إصدار
  .mcp.json                              python3 ${CLAUDE_PLUGIN_ROOT}/server/ec_mcp.py
  server/ec_mcp.py                       خادم MCP (stdio، مكتبة Python القياسية فقط)
  server/record.js                       تسجيل الميكروفون على الماك (osascript، بلا تثبيت)
  server/ec_edit.py                      تعديل الدروس (مكتبة Python القياسية فقط + FFmpeg التطبيق)
  skills/explain-converter/SKILL.md      تعليمات Claude بالعربية
```

## الخادم
- يجد التطبيق: الماك `/Applications` أو `~/Applications` ← `Contents/MacOS/<CFBundleExecutable> -m explain_converter`، والخطوط `Contents/Resources/fonts`. الويندوز `%LOCALAPPDATA%\Programs\Explain Converter\ExplainConverterEngine.exe` والخطوط `_internal\fonts` (**لم يُجرَّب على ويندوز بعد**). `EC_APP_PATH` لمكان آخر.
- الأدوات: `converter_info`، `find_projects` (مجلد أو Spotlight)، `inspect_project` (+ صور الشرائح حتى 12 بعرض 320)، `convert` (whole / each / parts)، `conversion_status`، `cancel_conversion`، `reveal_in_folder`.
- التحويل في الخلفية، واحد في كل مرة. الإلغاء SIGTERM (توقف المحرك النظيف) ثم kill بعد 20 ثانية. إغلاق Claude يلغي الجاري.
- الأسماء بقواعد التطبيق والمحرك (`sanitize_filename`، «الاسم — شريحة N»، «الاسم — شرائح …»، اسم الجزء = اسم الملف، الاسم المكرر ← «(2)»). الشرائح الفارغة لا تُرسل للمحرك.
- المكان الافتراضي (طلب زاهر 17 ديسمبر 2026): الفيديو الكامل بجانب المشروع مباشرة، والشرائح/الأجزاء في مجلد فرعي واحد باسم الفيديو داخل مجلد المشروع.
- تقرير المحرك `.report.json` والسجل يُنقلان إلى `~/Library/Application Support/ExplainConverter/claude-plugin/logs`، فلا يبقى بجانب الفيديو إلا الفيديو.

## تعديل الدروس (1.1.0، 27 ديسمبر 2026)
طلب زاهر: التعديل من البلجن فقط، **وواجهة التطبيق لا تتغير**. النطاق: صوت، نص، كتابة، صورة. حذف الشرائح خارج النطاق بقراره.
- الأدوات: `lesson_contents` (معرّفات، سكتات، خريطة خطوط مرقّمة)، `play_sound`، `edit_lesson`.
- **الأصل يُقرأ فقط.** الناتج «الاسم (معدّل).explain»؛ كل التعديلات أو لا شيء. يُكتب ملف مؤقت، ويُقرأ كاملاً ويقارن، وتُفحص بصمة الأصل، ثم يأخذ اسمه، ثم يفحصه محرك التطبيق (`inspect`) وإن فشل يُحذف.
- كل ملف track يُقرأ ويُعاد توليده ويجب أن يطابق بايتاً ببايت، وإلا يُرفض التعديل.
- الصوت: صوت الشريحة المسجّل كله (كل القطع في `MCSoundtrack` بمستوياتها) يصير ملفاً واحداً جديداً، ويُرمَّز مرة واحدة ثم يُفك ويقارن (إزاحة = رفض). المقطع الأطول يضيف إطارات: كل tracks الشريحة بعد نهاية الجزء تتأخر بالقدر نفسه. القص ينزلق إلى أقرب سكتة (0.4 ث). مستوى المقطع يوازَن مع الشريحة.
- النص: يُغيَّر المختلف من الحروف فقط داخل RTF. قيم tracks النص `(طول UTF-16، 0، "")` تعني «لا تغيير» فيُحدَّث الطول.
- الكتابة: `ink_replace` يعيد بناء خطوط الرسم وtrack ‏`Drawing` في مكان القديم نفسه (فتبقى الممحاة والظهور والترتيب)، ويسرّع الكتابة إن ضاق الوقت ولا يؤخر ما بعدها. إذا حُذفت كل خطوط العنصر يبقى خط شفاف.
- الصورة: أصل جديد (asset) دائماً، لأن الأصل القديم قد تستعمله شرائح أخرى.
- **التسجيل من البلجن (1.2.0، طلب زاهر: «خليها سهلة قدر الإمكان»):** `record_voice` يفتح نوافذ صغيرة (سجّل ← تم ← يسمعه في مكانه ← اعتماد/إعادة) ويرجع المقطع. كل نداء ينتظر 40 ثانية كحد أقصى ثم يُعاد بـ `id`. التسجيل بـ `AVAudioRecorder` داخل `osascript` وليس FFmpeg التطبيق، لأن التطبيق موقَّع بلا صلاحية `audio-input` والتطبيق لا يتغير. إذن الميكروفون يُطلب باسم Claude. البديل `recent_recordings` (آخر ملفات الصوت في Downloads وDesktop). التسجيلات في `claude-plugin/recordings` وتُحذف بعد 30 يوماً. **الميكروفون لم يُجرَّب على ماك حقيقي بعد.**
- غير مؤكد: فتح النسخة في Explain Everything. صوره المخزنة (`DrawingSnapshot`، `Thumbnails`) تبقى قديمة.

## الاختبار (بلا GitHub Actions)
في بيئة Claude السحابية بالمحرك من المصدر: venv فيه numpy وpillow وopencv-python-headless وfonttools، ثم:
`EC_ENGINE_CMD='["<venv>/bin/python","<repo>/src/app/ec_app_main.py","-m","explain_converter"]' EC_ENGINE_PATH=<repo>/src/engine/engine_TEST_macos_phase3.6.3_20261217 EC_FONTS_DIR=<repo>/src/fonts EC_PLUGIN_DIR=/tmp/ecplug EC_FFMPEG=$(which ffmpeg) python3 server/ec_mcp.py` وإرسال رسائل JSON-RPC عبر stdin.
- 20 ديسمبر 2026 (1.0.0): كل الأدوات على `D_project.explain`؛ فيديو الشريحة 2 من الخادم مطابق إطاراً بإطار (framemd5) لأمر التطبيق المباشر؛ الإلغاء وإغلاق الخادم لا يتركان عمليات ولا ملفات ناقصة.
- 27 ديسمبر 2026 (1.1.0): `tests/test_edit.py` `EC_FFMPEG=$(which ffmpeg) python3 tests/test_edit.py <ملف درس اختبار>` (الدرس من المستودع الخاص، لا يُنسخ هنا)، ومقارنة فيديو قبل/بعد: الشرائح التي لم تُعدَّل متطابقة، وصوت القطع مطابق لصوت المحرك.
- 1.2.0: `EC_FFMPEG=$(which ffmpeg) python3 tests/test_record.py <ملف درس اختبار>`: تسلسل النوافذ بـ osascript بديل.
- التجربة الحقيقية على ماك زاهر بالتطبيق المثبّت.

## قواعد زاهر
- الرد بالعربية ومختصر. `git pull --rebase` قبل العمل وقبل كل دفع. نبّه قبل أي تغيير قد يضر. ارفع بنفسك.
