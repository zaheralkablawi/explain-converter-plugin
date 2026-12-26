# Explain Converter — Claude plugin

Converts Explain Everything projects (`.explain`) to MP4 from a conversation with Claude, using the **Explain Converter app installed on the same computer**. The plugin runs the app's own engine with the app's own command line, so the video, its quality and its speed are the same as in the app. Nothing is sent anywhere: everything runs locally.

It can also correct a recorded lesson: replace a wrong part of the voice with a new recording, change typed text, delete / recolour / move handwriting or replace it with a copy of your own, and swap a picture. The original file is never changed; the result is a new file next to it.

For UULA staff. The repository is public so staff can install it without GitHub access; it holds only this plugin (no engine, fonts or lessons).

## What it needs
- Explain Converter installed (Mac: `/Applications/Explain Converter.app`; Windows: the normal installer).
- Claude Code, or a Cowork task running on the same computer. Web and mobile chats cannot run it.
- `python3` (on the Mac it comes with the Xcode command line tools: `xcode-select --install` once if missing).

## Install
Claude Code:
```
/plugin marketplace add zaheralkablawi/explain-converter-plugin
/plugin install explain-converter@uula-tools
```
Claude app (Cowork): Customize → Plugins → Add → Add marketplace → `zaheralkablawi/explain-converter-plugin`, then install **Explain Converter**.

## Use
"حوّل الدرس 2.6.c إلى فيديو" — "فيديو لكل شريحة من هذا الملف" — "حوّل كل ملفات هذا المجلد بدقة 720" — "في الشريحة 3 عند 0:12 قلت خطأ، سجّل".

## Files
```
.claude-plugin/marketplace.json          the marketplace (uula-tools)
plugins/explain-converter/
  .claude-plugin/plugin.json
  .mcp.json                              starts the local server
  server/ec_mcp.py                       MCP server (Python standard library only)
  server/record.js                       microphone recording on the Mac
  server/ec_edit.py                      lesson editing (Python standard library only)
  skills/explain-converter/SKILL.md      how Claude uses the tools (Arabic)
```
See `CLAUDE.md` for how it works and the rules.
