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

## The exam screen (0.2.0)

Light only, laid out like the digital SAT, in MakonBook colours:

- Reading and Writing: the passage on the left, the question on the right; the divider can be dragged.
  Math: one centred column (a figure sits above the question).
- Header: the section and its **Directions**, the clock (**Hide** / **Show**; it comes back by itself at
  5 minutes), and the tools: **Highlight**, **Calculator**, **Reference**, **Text**.
- **Highlight**: select words in the passage or the question; click a highlight to remove it.
- **Text**: five text sizes (also Ctrl + / Ctrl − / Ctrl 0), Sans or Serif, normal or wide line spacing,
  and a **Line reader** (a strip that follows the mouse). Kept on this computer.
- Each question: **Mark for Review** and **ABC** (cross out choices; **Undo** brings one back). An answer
  box shows an **Answer preview** (5/2 as a fraction).
- Footer: the student's name, whether the answers are saved, **Question N of M** (the question map:
  answered, unanswered, marked), **Back** / **Next**. After the last question comes **Check your work**,
  where the student presses **Finish the exam**.
- **Calculator** and **Reference** (the SAT formula sheet) appear only in a Math session, and only
  when the exam variant allows them. The coordinator answers two Yes/No questions when publishing the
  variant (Import center) and can change them on the variant's import page or in the session room.
  The calculator is MakonBook's own graphing calculator (`renderer/calc/`), built into the app: no
  internet, no licence fee. It sits in a pane docked on the left of the question (drag its edge to resize,
  **Expand** / **Collapse**) and works like the graphing calculator on the digital SAT:
  - an expression list with real formula fields (MathLive, MIT licence): `y = x^2 - 4`, `f(x) = …`,
    `x = 3`, circles and other equations in x and y, inequalities (shaded), points `(2, 3)`;
  - numbers are evaluated at once (`= 14`, fraction ⇄ decimal), `a = 1` gets a slider, a missing letter
    offers "add slider";
  - grey points of interest on the selected curve: zeros, turning points, the y-intercept and
    intersections — click one to keep its coordinates; drag along a curve to trace it;
  - tables (x₁, y₁) with their points plotted, statistics (mean, median, stdev, min, max, count, total)
    and regressions such as `y_1 ~ mx_1 + b` or `y_1 ~ ab^{x_1}` (parameters and R²);
  - a keypad (numbers, functions, letters), degrees / radians, grid, undo / redo, zoom, default view.
  The student's work stays for the whole exam (closing the pane or restarting the app keeps it).
  The maths (`calc/math.js`) has its own unit tests: `node --test test/`.

Marks, crossed-out choices and highlights stay on the computer until the exam ends; answers go to the
server as before.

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
npm install          # also copies KaTeX and MathLive into renderer/vendor
npm test             # unit tests (no Electron needed)
npm start            # run against makonbook.uz
npm run start:local  # run against http://127.0.0.1:8000
npm run dist:win     # Windows installer in dist/
```

GitHub Actions (`.github/workflows/desktop.yml`) runs the tests on every change in `desktop/`.
A manual run builds the installer as an artifact; a tag `desktop-v0.2.1` also attaches it to a release,
which is what students download (`MAKONBOOK_EXAM_APP_URL`, default the latest release page).

The installer is not code-signed yet, so Windows SmartScreen shows “Unknown publisher → Run anyway”.
