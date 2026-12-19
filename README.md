# Jarvis: a voice assistant for your Windows laptop

Jarvis is a Jarvis-style voice assistant for Windows 10 and 11, written in Python.
Say "Hey Jarvis" and it wakes up with a start-up show and a glowing galaxy orb,
then listens and answers out loud.

Made by **Kabir Singh (Madhvendra Singh)**.

## What it does

- Wakes on "Hey Jarvis" and stays quiet until then
- Opens apps, folders and websites, sets the volume, types for you, does sums
- Plays songs on YouTube or Spotify
- Answers anything else with an AI of your choice (Claude, ChatGPT or Gemini)
- Sharper hearing with Whisper, with Vosk as the offline fallback
- Learns your voice so it answers only you
- Laptop health scan (it only looks; every fix waits for your yes)
- Optional phone alerts when a long job, like a video export, finishes

Full details are in `READ ME FIRST.txt`.

## Install

1. Download this repo (Code > Download ZIP) and extract it.
2. Double-click `Install Jarvis.bat`. If Windows says "Windows protected your PC",
   click "More info", then "Run anyway".
3. Wait until it says "All done". Jarvis starts by itself and sits as a blue
   icon near the clock.

## Add your own AI key

No keys are included in this repo. To set up your own:

1. Copy `settings.example.json` to `settings.json` in the same folder
   (Jarvis also makes `settings.json` by itself on first start).
2. Paste one key between the quote marks: `anthropic_api_key`,
   `openai_api_key` or `gemini_api_key`.
3. Set `ai_provider` to `"claude"`, `"chatgpt"` or `"gemini"` and save.

Or double-click "Jarvis AI key" on your desktop after installing.

`settings.json` is in `.gitignore`, so your key never gets committed.

## Uninstall

Double-click `Uninstall Jarvis.bat`.
