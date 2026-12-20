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
  skills/explain-converter/SKILL.md      تعليمات Claude بالعربية
```

## الخادم
- يجد التطبيق: الماك `/Applications` أو `~/Applications` ← `Contents/MacOS/<CFBundleExecutable> -m explain_converter`، والخطوط `Contents/Resources/fonts`. الويندوز `%LOCALAPPDATA%\Programs\Explain Converter\ExplainConverterEngine.exe` والخطوط `_internal\fonts` (**لم يُجرَّب على ويندوز بعد**). `EC_APP_PATH` لمكان آخر.
- الأدوات: `converter_info`، `find_projects` (مجلد أو Spotlight)، `inspect_project` (+ صور الشرائح حتى 12 بعرض 320)، `convert` (whole / each / parts)، `conversion_status`، `cancel_conversion`، `reveal_in_folder`.
- التحويل في الخلفية، واحد في كل مرة. الإلغاء SIGTERM (توقف المحرك النظيف) ثم kill بعد 20 ثانية. إغلاق Claude يلغي الجاري.
- الأسماء بقواعد التطبيق والمحرك (`sanitize_filename`، «الاسم — شريحة N»، «الاسم — شرائح …»، اسم الجزء = اسم الملف، الاسم المكرر ← «(2)»). الشرائح الفارغة لا تُرسل للمحرك.
- المكان الافتراضي (طلب زاهر 17 ديسمبر 2026): الفيديو الكامل بجانب المشروع مباشرة، والشرائح/الأجزاء في مجلد فرعي واحد باسم الفيديو داخل مجلد المشروع.
- تقرير المحرك `.report.json` والسجل يُنقلان إلى `~/Library/Application Support/ExplainConverter/claude-plugin/logs`، فلا يبقى بجانب الفيديو إلا الفيديو.

## الاختبار (بلا GitHub Actions)
في بيئة Claude السحابية بالمحرك من المصدر: venv فيه numpy وpillow وopencv-python-headless وfonttools، ثم:
`EC_ENGINE_CMD='["<venv>/bin/python","<repo>/src/app/ec_app_main.py","-m","explain_converter"]' EC_ENGINE_PATH=<repo>/src/engine/engine_TEST_macos_phase3.6.3_20261217 EC_FONTS_DIR=<repo>/src/fonts EC_PLUGIN_DIR=/tmp/ecplug python3 server/ec_mcp.py` وإرسال رسائل JSON-RPC عبر stdin.
- 20 ديسمبر 2026 (1.0.0): كل الأدوات على `D_project.explain`؛ فيديو الشريحة 2 من الخادم مطابق إطاراً بإطار (framemd5) لأمر التطبيق المباشر؛ الإلغاء وإغلاق الخادم لا يتركان عمليات ولا ملفات ناقصة.
- التجربة الحقيقية على ماك زاهر بالتطبيق المثبّت.

## قواعد زاهر
- الرد بالعربية ومختصر. `git pull --rebase` قبل العمل وقبل كل دفع. نبّه قبل أي تغيير قد يضر. ارفع بنفسك.
