# MakonBook Exam (Windows)

The app students write Mid-term and Final exams in. The server side lives in
`apps/sat/exam_app.py` (API `/api/exam-app/v1/`) and the coordinator's “Room and results” page.

## How an exam goes

1. The Exam Coordinator (Django group “Exam Coordinator”) → Exams → adds a session. Every session is written in the app.
2. In the room the coordinator opens **Room and results** and presses **Open the session**: a 6-letter room code appears.
3. Students start MakonBook Exam, sign in with their MakonBook login, choose the exam and type the code.
4. Every answer is saved on the server at once. Without internet the app keeps answers encrypted on disk
   and sends them when the connection is back. The server keeps the time.
5. The coordinator watches who is writing, finished or offline, and how many warnings each student has;
   **Close the session** stops everyone. Otherwise the session closes by itself 10 minutes after the time:
   who wrote is checked by the key, who never joined is absent. The coordinator publishes the results.

## What the app does against cheating

- Full screen (kiosk), always on top, no menu, cannot be closed during the exam.
- Screenshots and screen recording show a black window (Windows content protection).
- No developer tools, reload, printing, copy or paste during the exam.
- Refuses to start with a second screen, a virtual machine or remote-control / screen-sharing programs
  (AnyDesk, TeamViewer, RustDesk, Zoom, OBS, Discord …) and re-checks every 30 seconds.
- Leaving the window, a new screen, a quit attempt or dev-tools keys are reported to the exam coordinator.
- Each student gets the questions in their own order; a watermark with their name covers the screen.
- Only the app is served by the API (`X-MakonBook-App` header). This keeps browsers out but is not
  cryptographic proof: the person in the room is still part of the protection.

## Build

Needs Node.js 20.

```
cd desktop
npm install          # also copies KaTeX into renderer/vendor
npm test             # unit tests (no Electron needed)
npm start            # run against makonbook.uz
npm run start:local  # run against http://127.0.0.1:8000
npm run dist:win     # Windows installer in dist/
```

GitHub Actions (`.github/workflows/desktop.yml`) runs the tests on every change in `desktop/`.
A manual run builds the installer as an artifact; a tag `desktop-v0.1.0` also attaches it to a release,
which is what students download (`MAKONBOOK_EXAM_APP_URL`, default the latest release page).

The installer is not code-signed yet, so Windows SmartScreen shows “Unknown publisher → Run anyway”.
