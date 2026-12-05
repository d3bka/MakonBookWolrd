"""V126: MakonBook interface translations (Russian, Uzbek Latin).

GNU gettext is not needed: this script writes locale/<lang>/LC_MESSAGES/django.po and compiles
django.mo with polib (pip install polib). Run it after changing a translation:

    python locale/build_translations.py

Each entry: English msgid → (Russian, Uzbek). V127 adds the cabinet pages (cabinet_v127.py), with
plural forms and message contexts.
"""
import pathlib

import polib

from cabinet_v127 import T as CABINET, TC, TP

T = {
    # student shell
    "Competitive games are being prepared. Coming soon.": ("Соревновательные игры готовятся. Скоро.", "Musobaqa oʻyinlari tayyorlanmoqda. Tez orada."),
    "Student workspace": ("Кабинет ученика", "Oʻquvchi kabineti"),
    "Browse practice": ("Выбрать тест", "Test tanlash"),
    "Search": ("Поиск", "Qidiruv"),
    "Notifications": ("Уведомления", "Bildirishnomalar"),
    "Study": ("Учёба", "Oʻqish"),
    "Home": ("Главная", "Bosh sahifa"),
    "Mistakes": ("Ошибки", "Xatolar"),
    "Practice": ("Практика", "Mashq"),
    "Homework": ("Домашние задания", "Uy vazifalari"),
    "Calendar": ("Календарь", "Taqvim"),
    "Exams": ("Экзамены", "Imtihonlar"),
    "Tests": ("Тесты", "Testlar"),
    "World": ("World", "World"),
    "UPCOMING": ("СКОРО", "TEZ ORADA"),
    "Learning spaces": ("Обучение", "Taʼlim"),
    "Classrooms": ("Классы", "Sinflar"),
    "Vocabulary": ("Словарь", "Lugʻat"),
    "AP Classes": ("AP-классы", "AP darslari"),
    "Progress": ("Прогресс", "Rivojlanish"),
    "Explore": ("Ещё разделы", "Boshqa boʻlimlar"),
    "Messages": ("Сообщения", "Xabarlar"),
    "Friends": ("Друзья", "Doʻstlar"),
    "Support sessions": ("Занятия с ментором", "Mentor darslari"),
    "Events": ("Пробные экзамены", "Sinov imtihonlari"),
    "Placement Tests": ("Тесты на уровень", "Daraja testlari"),
    "Question Bank": ("Банк вопросов", "Savollar banki"),
    "Ranking": ("Рейтинг", "Reyting"),
    "Mentors": ("Менторы", "Mentorlar"),
    "Admissions": ("Поступление", "Qabul"),
    "More": ("Ещё", "Yana"),
    "Universities": ("Университеты", "Universitetlar"),
    "Help & Support": ("Помощь", "Yordam"),
    "Account": ("Аккаунт", "Hisob"),
    "Profile": ("Профиль", "Profil"),
    "Settings": ("Настройки", "Sozlamalar"),
    "Switch theme": ("Сменить тему", "Mavzuni almashtirish"),
    "Log out": ("Выйти", "Chiqish"),
    "Search pages, tests, classrooms, mentors…": ("Поиск страниц, тестов, классов, менторов…", "Sahifalar, testlar, sinflar, mentorlarni qidirish…"),
    "Close navigation": ("Закрыть меню", "Menyuni yopish"),
    "Open navigation": ("Открыть меню", "Menyuni ochish"),
    "Collapse navigation": ("Свернуть меню", "Menyuni yigʻish"),
    "Start typing at least 2 characters.": ("Введите хотя бы 2 символа.", "Kamida 2 ta belgi kiriting."),
    "move": ("выбор", "tanlash"),
    "open": ("открыть", "ochish"),
    "close": ("закрыть", "yopish"),
    "Deadlines, classroom updates and account activity.": ("Дедлайны, новости классов и аккаунта.", "Muddatlar, sinf yangiliklari va hisob faoliyati."),
    "Read all": ("Прочитать все", "Hammasini oʻqish"),
    "No notifications yet.": ("Уведомлений пока нет.", "Hozircha bildirishnoma yoʻq."),
    "New account notifications will appear here.": ("Новые уведомления появятся здесь.", "Yangi bildirishnomalar shu yerda chiqadi."),
    "%(t)s ago": ("%(t)s назад", "%(t)s oldin"),
    "More features": ("Другие разделы", "Boshqa boʻlimlar"),
    "Everything that is not in your main sidebar.": ("Всё, чего нет в основном меню.", "Asosiy menyuda boʻlmagan hamma narsa."),
    "Assigned SAT questions": ("Назначенные вопросы SAT", "Berilgan SAT savollari"),
    "Teacher rating": ("Рейтинг от учителя", "Oʻqituvchi reytingi"),
    "MakonBook teachers": ("Учителя MakonBook", "MakonBook oʻqituvchilari"),
    "Requirements, prices, SAT ranges": ("Требования, цены, баллы SAT", "Talablar, narxlar, SAT ballari"),
    "Step-by-step course": ("Пошаговый курс", "Bosqichma-bosqich kurs"),
    "AI Assistant": ("AI-помощник", "AI yordamchi"),
    "Planned": ("Скоро", "Rejada"),
    "Close": ("Закрыть", "Yopish"),
    "Customize sidebar": ("Настроить меню", "Menyuni sozlash"),
    "Drag items between sections, rename sections, or create your own. You can also drag directly in the expanded sidebar.": (
        "Перетаскивайте пункты между разделами, переименовывайте разделы или создавайте свои. Перетаскивать можно и прямо в раскрытом меню.",
        "Bandlarni boʻlimlar orasida suring, boʻlimlarni qayta nomlang yoki oʻzingiznikini yarating. Ochiq menyuda ham surish mumkin."),
    "Reset": ("Сбросить", "Tiklash"),
    "Save layout": ("Сохранить", "Saqlash"),
    # Settings
    "Settings, not another profile page.": ("Настройки", "Sozlamalar"),
    "Appearance, workspace controls, maintenance, support and account links are kept separate from your personal information.": (
        "Язык, оформление, поддержка и аккаунт — отдельно от личных данных.",
        "Til, koʻrinish, yordam va hisob — shaxsiy maʼlumotlardan alohida."),
    "Appearance": ("Оформление", "Koʻrinish"),
    "Theme changes apply to the whole MakonBook workspace, including the sidebar.": ("Тема меняется во всём кабинете, включая меню.", "Mavzu butun kabinetda, menyu bilan birga oʻzgaradi."),
    "Language": ("Язык", "Til"),
    "Menus, notifications and messages. Tests stay in English, like the SAT.": (
        "Меню, уведомления и сообщения. Тесты остаются на английском, как на SAT.",
        "Menyu, bildirishnomalar va xabarlar. Testlar SATdagi kabi ingliz tilida qoladi."),
    "Save": ("Сохранить", "Saqlash"),
    "Language saved.": ("Язык сохранён.", "Til saqlandi."),
    "Color theme": ("Цветовая тема", "Rang mavzusi"),
    "System, Light or Dark": ("Системная, светлая или тёмная", "Tizim, yorugʻ yoki qorongʻi"),
    "Sidebar layout": ("Меню", "Menyu"),
    "Reorder or hide optional navigation items.": ("Порядок и скрытие пунктов меню.", "Menyu bandlari tartibi va yashirish."),
    "App maintenance": ("Обслуживание", "Texnik xizmat"),
    "Use these controls only when the interface is stuck or cached incorrectly.": (
        "Используйте, только если интерфейс завис или отображается неправильно.",
        "Faqat interfeys qotib qolsa yoki notoʻgʻri koʻrinsa foydalaning."),
    "Reset local workspace data": ("Сбросить локальные данные", "Mahalliy maʼlumotlarni tozalash"),
    "Clears sidebar layout and local UI preferences. Your server progress is not deleted.": (
        "Сбрасывает настройки меню на этом устройстве. Ваш прогресс не удаляется.",
        "Bu qurilmadagi menyu sozlamalarini tozalaydi. Natijalaringiz oʻchmaydi."),
    "Support lives here. Test-runner reporting stays inside tests, where question context can be attached automatically.": (
        "Связь с поддержкой. Об ошибке в вопросе сообщайте прямо из теста.",
        "Yordam bilan aloqa. Savoldagi xato haqida testning oʻzidan xabar bering."),
    "Contact support": ("Написать в поддержку", "Yordamga yozish"),
    "Email the MakonBook team": ("Письмо команде MakonBook", "MakonBook jamoasiga xat"),
    "Report a bug": ("Сообщить об ошибке", "Xato haqida xabar berish"),
    "Describe the issue and optionally attach a screenshot or PDF": ("Опишите проблему, можно приложить скриншот или PDF", "Muammoni yozing, skrinshot yoki PDF qoʻshish mumkin"),
    "Suggest a feature": ("Предложить идею", "Gʻoya taklif qilish"),
    "Tell us what MakonBook should do next and why it would help": ("Что добавить в MakonBook и чем это поможет", "MakonBookga nima qoʻshish kerak va bu qanday yordam beradi"),
    "Platform version": ("Версия платформы", "Platforma versiyasi"),
    "MakonBook on your phone": ("MakonBook на телефоне", "MakonBook telefoningizda"),
    "Install it like an app and get notifications about homework, results and reminders.": (
        "Установите как приложение и получайте уведомления о ДЗ, результатах и напоминания.",
        "Ilova sifatida oʻrnating va uy vazifalari, natijalar va eslatmalar haqida xabar oling."),
    "Notifications on this device": ("Уведомления на этом устройстве", "Bu qurilmada bildirishnomalar"),
    "Checking…": ("Проверяем…", "Tekshirilmoqda…"),
    "Install MakonBook": ("Установить MakonBook", "MakonBookni oʻrnatish"),
    "An icon on your home screen, opens without the browser bar": ("Иконка на главном экране, открывается без браузерной строки", "Bosh ekranda belgi, brauzer satrisiz ochiladi"),
    "Install on iPhone": ("Установка на iPhone", "iPhonega oʻrnatish"),
    "Installed": ("Установлено", "Oʻrnatilgan"),
    "You are using the MakonBook app.": ("Вы пользуетесь приложением MakonBook.", "Siz MakonBook ilovasidan foydalanyapsiz."),
    "Identity and security actions.": ("Профиль и безопасность.", "Profil va xavfsizlik."),
    "Name, email and account identity": ("Имя, почта и данные аккаунта", "Ism, pochta va hisob maʼlumotlari"),
    "Family access code": ("Код семьи", "Oila kodi"),
    "Share private practice, term grades and attendance with a parent": ("Покажите родителю тесты, оценки и посещаемость", "Ota-onangizga testlar, baholar va davomatni koʻrsating"),
    "Password & recovery": ("Пароль и восстановление", "Parol va tiklash"),
    "Reset your password using the verified recovery flow": ("Сброс пароля через подтверждённую почту или телефон", "Tasdiqlangan pochta yoki telefon orqali parolni tiklash"),
    "Sign out of this device": ("Выйти на этом устройстве", "Bu qurilmadan chiqish"),
    "Install": ("Установить", "Oʻrnatish"),
    "Turn on": ("Включить", "Yoqish"),
    # notices, push, e-mails
    "MakonBook notifications are on": ("Уведомления MakonBook включены", "MakonBook bildirishnomalari yoqildi"),
    "New homework, results and reminders will appear here.": ("Здесь будут новые ДЗ, результаты и напоминания.", "Bu yerda yangi uy vazifalari, natijalar va eslatmalar chiqadi."),
    "Hello, %(name)s!": ("Здравствуйте, %(name)s!", "Assalomu alaykum, %(name)s!"),
    "See which questions you got right:": ("Какие вопросы решены верно:", "Qaysi savollarga toʻgʻri javob berganingiz:"),
}

overlap = set(T) & set(CABINET)
assert not overlap, f"msgids defined twice: {sorted(overlap)}"
T.update(CABINET)

ROOT = pathlib.Path(__file__).resolve().parent
for index, language in enumerate(("ru", "uz")):
    po = polib.POFile()
    po.metadata = {
        "Project-Id-Version": "MakonBook", "Language": language, "MIME-Version": "1.0",
        "Content-Type": "text/plain; charset=UTF-8", "Content-Transfer-Encoding": "8bit",
        "Plural-Forms": "nplurals=3; plural=(n%10==1 && n%100!=11 ? 0 : n%10>=2 && n%10<=4 && (n%100<10 || n%100>=20) ? 1 : 2);"
        if language == "ru" else "nplurals=2; plural=(n != 1);",
    }
    for msgid, pair in T.items():
        flags = ["python-format"] if "%(" in msgid else []
        po.append(polib.POEntry(msgid=msgid, msgstr=pair[index], flags=flags))
    for (singular, plural), forms in TP.items():
        flags = ["python-format"] if "%(" in singular + plural else []
        po.append(polib.POEntry(msgid=singular, msgid_plural=plural, flags=flags,
                                msgstr_plural=dict(enumerate(forms[index]))))
    for (context, msgid), pair in TC.items():
        po.append(polib.POEntry(msgctxt=context, msgid=msgid, msgstr=pair[index]))
    folder = ROOT / language / "LC_MESSAGES"
    folder.mkdir(parents=True, exist_ok=True)
    po.save(str(folder / "django.po"))
    po.save_as_mofile(str(folder / "django.mo"))
    print(language, len(po), "messages")
