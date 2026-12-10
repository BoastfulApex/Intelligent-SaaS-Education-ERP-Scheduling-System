"""
Tayyor dars jadvalini Excel'dan import qilish — VAQTINCHALIK imkoniyat.

Nega kerak: bir necha oy davomida jadval qo'lda (Excel'da) tuziladi va uni
tizimga kiritish kerak. Solver (`solver.py`) ga BU FAYL UMUMAN TEGMAYDI —
ikkalasi mustaqil yo'l, keyinchalik bu modulni o'chirib tashlash yetarli.

Kutilayotgan fayl ko'rinishi (real fayl bo'yicha o'lchangan, 2026-12-09):
har GURUH alohida sheet, sarlavha qatoridan keyin 8 ta ustun —

    Sana | Hafta kunlari | Juftlik | Vaqt | Modul nomi | Turi | O'qituvchi | Joy

  * `Sana` faqat kun boshida turadi (birlashtirilgan katak) — pastga to'ldiriladi
  * `Modul nomi` oldida modul raqami bo'ladi ("3.5. Sport ...") — kesib tashlanadi
  * `O'qituvchi` unvon bilan ("p.f.n., dotsent B.Sh.Nurbayev")
  * `Turi` — nazariy / amaliy / ko'chma mashg'ulot / mustaqil ta'lim

O'lchangan moslik (1476 qator, 21 guruh sheeti): sana 100%, vaqt→para 100%,
fan nomi 91%, o'qituvchi 69% aniq. Qolgani yaratiladi yoki o'tkazib yuboriladi.
"""
import re
import hashlib
import datetime

import pandas as pd
from django.core.cache import caches
from django.db import transaction

from academic.models import Group, Para, Shift, Subject
from organizations.models import Room
from scheduling.models import Schedule, ScheduleEntry, Teacher

# ── Normallashtirish ────────────────────────────────────────────────────────
# Bazada ham, Excel'da ham kirill/lotin ko'rinishdosh harflar ARALASH uchraydi
# (masalan bazadagi "Аrzibaeyv" kirill "А" bilan boshlanadi). Solishtirishdan
# oldin ikkalasini ham bitta ko'rinishga keltiramiz.
_HOMO = {'А': 'A', 'В': 'B', 'С': 'C', 'Е': 'E', 'Н': 'H', 'К': 'K', 'М': 'M',
         'О': 'O', 'Р': 'P', 'Т': 'T', 'Х': 'X', 'У': 'Y', 'І': 'I',
         'а': 'a', 'с': 'c', 'е': 'e', 'о': 'o', 'р': 'p', 'х': 'x', 'у': 'y'}

_APOS = ('’', '‘', 'ʻ', 'ʼ', '`', '´')

_TITLES = ("katta o'qituvchi", "o'qituvchi", "professor", "dotsent", "dots.",
           "prof.", "p.f.n.", "p.f.d.", "t.f.n.", "f.f.n.", "b.f.n.", "i.f.n.",
           "(phd)", "(dsc)", "phd", "dsc")

_MODUL_RE = re.compile(r'^\s*\d+\s*\.\s*\d+\s*\.?\s*(.*)$', re.S)
_TIME_RE = re.compile(r'(\d{1,2})[.:](\d{2})\s*[-–—]\s*(\d{1,2})[.:](\d{2})')
_ROMAN = {'I': 1, 'II': 2, 'III': 3, 'IV': 4, 'V': 5, 'VI': 6}


def _fold(s):
    """Kirill ko'rinishdoshlari → lotin, apostroflar bir xil, kichik harf."""
    s = ''.join(_HOMO.get(c, c) for c in (s or ''))
    for a in _APOS:
        s = s.replace(a, "'")
    return s.lower()


def _norm_name(s):
    """Fan/guruh nomini solishtirish uchun: apostrof va tinish belgisiz."""
    s = _fold(s).replace("o'", 'o').replace("g'", 'g')
    s = re.sub(r'[^a-z0-9 ]+', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


def _surname(raw):
    """Unvonlarni tashlab, familiyani (eng uzun harfiy bo'lak) qaytaradi."""
    s = _fold(raw)
    for t in _TITLES:
        s = s.replace(t, ' ')
    s = re.sub(r"[^a-z' ]+", ' ', s)
    parts = [p.strip("'") for p in s.split() if len(p.strip("'")) >= 3]
    return max(parts, key=len) if parts else ''


def _loose(s):
    """Imlo variantlarini bir xil qiladi: Nurbayev/Nurboyev, Kobulov/Qobulov.

    DIQQAT: bu FAQAT bir xil familiyaning turli yozilishini bog'lash uchun.
    Yaqinlik bo'yicha taxmin (fuzzy) ATAYLAB ishlatilmaydi — sinovda u
    `Ismoilova`ni `Isroilov`ga, `Ermatov`ni `Ne'matov`ga bog'lab yubordi,
    ya'ni darsni BOSHQA odamga yozib qo'yardi.
    """
    s = s.replace('dj', 'j').replace('ts', 's').replace('kh', 'x')
    s = s.replace('q', 'k').replace('p', 'b')
    for v in 'aeiouy':
        s = s.replace(v, '0')
    return s


_SKIP_TYPE = ('mustaqil',)        # mustaqil ta'lim/tayyorgarlik — dars emas
_VACANT = ('vakant', 'bosh', "bo'sh")

_LESSON_TYPE = {
    'nazariy': 'lecture',
    'amaliy': 'practice',
    "ko'chma": 'field',
    "ko'chma mashgulot": 'field',
}


def _lesson_type(raw):
    f = _norm_name(raw)
    if not f:
        return 'practice'            # bo'sh katak — amaliy deb olinadi
    if f.startswith('nazariy'):
        return 'lecture'
    if f.startswith('kochma'):
        return 'field'
    if f.startswith('amaliy'):
        return 'practice'
    return 'practice'


# ── 1-bosqich: faylni o'qish (bazaga TEGMAYDI) ─────────────────────────────
def parse_workbook(file):
    """Excel'ni o'qiydi. Qaytaradi: [{'sheet', 'rows', 'times'}].

    Hech qanday baza so'rovi yo'q — shuning uchun preview tez ishlaydi va
    xato faylda ham hech narsa o'zgarmaydi.
    """
    xl = pd.ExcelFile(file)
    out = []
    for name in xl.sheet_names:
        df = pd.read_excel(xl, sheet_name=name, header=None, dtype=str)

        hdr = None
        for i in range(min(10, len(df))):
            joined = _fold(' '.join(
                '' if pd.isna(v) else str(v) for v in df.iloc[i]))
            if 'modul nomi' in joined:
                hdr = i
                break
        if hdr is None:
            continue                      # jadval emas (хафталик, TAQSIMOT, ...)

        rows, times, cur_date = [], set(), None
        for i in range(hdr + 1, len(df)):
            r = df.iloc[i].tolist()

            def cell(k):
                if k >= len(r) or pd.isna(r[k]):
                    return ''
                return re.sub(r'\s+', ' ', str(r[k])).strip()

            d_raw, roman, vaqt = cell(0), cell(2), cell(3)
            modul, ltype, teacher, joy = cell(4), cell(5), cell(6), cell(7)

            if d_raw:
                try:
                    cur_date = pd.to_datetime(d_raw).date()
                except Exception:
                    pass
            if not (modul or teacher or vaqt):
                continue
            if any(x in _fold(ltype) for x in _SKIP_TYPE):
                continue                  # mustaqil ta'lim — dars emas
            if cur_date is None:
                continue

            m = _TIME_RE.search(vaqt)
            start = None
            if m:
                start = datetime.time(int(m.group(1)), int(m.group(2)))
                times.add(start)

            mm = _MODUL_RE.match(modul)
            rows.append({
                'excel_row': i + 1,
                'date': cur_date,
                'start': start,
                'order': _ROMAN.get(roman.upper()),
                'subject_raw': (mm.group(1) if mm else modul).strip(),
                'lesson_type': _lesson_type(ltype),
                'teacher_raw': teacher,
                'room_raw': joy,
            })

        if rows:
            out.append({'sheet': name, 'rows': rows, 'times': sorted(times)})
    return out


def parse_workbook_cached(file):
    """`parse_workbook` + kesh (fayl mazmuni xeshi bo'yicha, 1 soat).

    Sahifa har bir guruh tanlanganda faylni qayta yuboradi — katta faylni har
    safar qaytadan o'qish bir necha soniya oladi. Kesh diskda (`CACHES['import']`),
    chunki gunicorn workerlari xotirani bo'lishmaydi.
    """
    digest = hashlib.sha256()
    for chunk in file.chunks():
        digest.update(chunk)
    file.seek(0)
    key = f'import:{digest.hexdigest()}'
    cache = caches['import']
    parsed = cache.get(key)
    if parsed is None:
        parsed = parse_workbook(file)
        cache.set(key, parsed)
    return parsed


# ── 2-bosqich: bazaga moslash ──────────────────────────────────────────────
def _pick_shift(org, times):
    """Sheetdagi dars vaqtlarini TO'LIQ qoplaydigan eng ixcham smena.

    Bir xil vaqt bir necha smenada uchraydi (09:00 — ham 1-smena, ham
    4 paralik smenada), shuning uchun "kamroq ortiqcha parasi bor" smena
    tanlanadi.
    """
    best = None
    for sh in Shift.objects.filter(organization=org):
        paras = list(Para.objects.filter(shift=sh))
        have = {p.start_time for p in paras}
        if not paras or not set(times) <= have:
            continue
        extra = len(paras) - len(times)
        if best is None or extra < best[0]:
            best = (extra, sh, {p.start_time: p for p in paras})
    return (best[1], best[2]) if best else (None, {})


def _translit(s):
    """Kirill sheet nomini lotinga — guruhni TAKLIF qilish uchun (majbur emas)."""
    m = {'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'yo',
         'ж': 'j', 'з': 'z', 'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm',
         'н': 'n', 'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u',
         'ф': 'f', 'х': 'x', 'ц': 'ts', 'ч': 'ch', 'ш': 'sh', 'щ': 'sh',
         'ъ': '', 'ы': 'i', 'ь': '', 'э': 'e', 'ю': 'yu', 'я': 'ya',
         'қ': 'q', 'ғ': 'g', 'ҳ': 'h', 'ў': 'o', 'ж': 'j'}
    return ''.join(m.get(c, c) for c in (s or '').lower())


def suggest_groups(org, parsed):
    """Har sheet uchun taklif qilinadigan guruh (foydalanuvchi o'zgartira oladi)."""
    groups = list(Group.objects.filter(organization=org))
    by_norm = {_norm_name(g.name): g.id for g in groups}
    out = {}
    for sh in parsed:
        key = _norm_name(_translit(sh['sheet']))
        gid = by_norm.get(key)
        if gid is None:                   # qisman moslik ("futbol-1" ichida)
            for nm, i in by_norm.items():
                if key and (key in nm or nm in key):
                    gid = i
                    break
        out[sh['sheet']] = gid
    return out


def date_bounds(parsed):
    """Fayldagi eng erta va eng kech sana — oraliq uchun boshlang'ich qiymat."""
    ds = [r['date'] for sh in parsed for r in sh['rows']]
    return (min(ds), max(ds)) if ds else (None, None)


def resolve(org, parsed, mapping, date_from=None, date_to=None):
    """Qatorlarni bazaga moslaydi. HECH NARSA SAQLAMAYDI.

    `mapping`: {sheet_nomi: group_id}. Ro'yxatda yo'q sheet o'tkazib yuboriladi.
    `date_from`/`date_to`: shu oraliqdan tashqaridagi qatorlar o'tkazib
    yuboriladi — bir hafta yoki bir necha kunni alohida yuklash uchun.
    Real faylda bu zarur bo'ldi: bitta sheetda o'tgan oydan qolib ketgan
    35 qator bor edi, oraliq berilsa ular o'z-o'zidan tushib qoladi.
    Qaytaradi: (sheetlar bo'yicha natija, yangi fanlar, yangi o'qituvchilar).
    """
    subjects = {}
    for s in Subject.objects.filter(organization=org):
        subjects.setdefault(_norm_name(s.name), s)

    teachers, teachers_loose = {}, {}
    for t in Teacher.objects.filter(organization=org).select_related('user'):
        full = f"{t.user.last_name or ''} {t.user.first_name or ''}".strip()
        sur = _surname(full)
        if sur:
            teachers.setdefault(sur, t)
            teachers_loose.setdefault(_loose(sur), t)

    rooms = {}
    for r in Room.objects.filter(building__organization=org).select_related('building'):
        rooms.setdefault(_norm_name(r.name), r)

    new_subjects, new_teachers = {}, {}
    sheets = []

    for sh in parsed:
        gid = mapping.get(sh['sheet'])
        if not gid:
            sheets.append({'sheet': sh['sheet'], 'skipped': True,
                           'rows': len(sh['rows'])})
            continue

        group = Group.objects.filter(id=gid, organization=org).first()
        shift, para_by_time = _pick_shift(org, sh['times'])
        items, problems, out_of_range = [], [], 0

        for row in sh['rows']:
            if date_from and row['date'] < date_from:
                out_of_range += 1
                continue
            if date_to and row['date'] > date_to:
                out_of_range += 1
                continue
            err = None
            para = para_by_time.get(row['start']) if row['start'] else None
            if para is None and row['order'] and shift:
                para = Para.objects.filter(shift=shift, order=row['order']).first()
            if para is None:
                err = 'para topilmadi'

            subj = subjects.get(_norm_name(row['subject_raw']))
            if subj is None and row['subject_raw']:
                new_subjects.setdefault(row['subject_raw'], 0)
                new_subjects[row['subject_raw']] += 1
            elif not row['subject_raw']:
                err = err or 'fan nomi bo\'sh'

            t_raw = row['teacher_raw']
            teacher, vacant = None, False
            if not t_raw or _norm_name(t_raw) in _VACANT:
                vacant = True
            else:
                sur = _surname(t_raw)
                teacher = teachers.get(sur) or teachers_loose.get(_loose(sur))
                if teacher is None:
                    new_teachers.setdefault(t_raw, 0)
                    new_teachers[t_raw] += 1

            items.append({**row, 'para': para, 'subject': subj,
                          'teacher': teacher, 'vacant': vacant, 'error': err,
                          'room': rooms.get(_norm_name(row['room_raw']))})
            if err:
                problems.append({'excel_row': row['excel_row'], 'error': err})

        sheets.append({
            'sheet': sh['sheet'], 'skipped': False, 'group': group,
            'shift': shift, 'rows': len(items),
            'out_of_range': out_of_range,
            'problems': problems, 'items': items,
        })

    return sheets, new_subjects, new_teachers


def _split_name(raw):
    """"o'qituvchi R.Ermatov" → ('Ermatov', 'R.'). Unvon tashlanadi."""
    s = raw
    for t in _TITLES:
        s = re.sub(re.escape(t), ' ', s, flags=re.I)
    s = re.sub(r'[,]+', ' ', s)
    s = re.sub(r'\s+', ' ', s).strip()
    # "R.Ermatov" yoki "B.Sh.Nurbayev" → initsial + familiya
    m = re.match(r"^((?:[A-Za-zА-Яа-я]\.\s*)+)([\w'’ʻ-]{3,})$", s)
    if m:
        return m.group(2).strip(), m.group(1).replace(' ', '').strip()
    parts = [p for p in s.split() if p]
    if not parts:
        return raw.strip()[:60], ''
    last = max(parts, key=len)
    rest = ' '.join(p for p in parts if p is not last)
    return last.strip(" .'"), rest.strip()


def _make_username(last, initials):
    """`accounts/views.py::upload_teachers` dagi bilan BIR XIL naqsh."""
    from accounts.models import User
    clean = lambda s: re.sub(r'[^a-z0-9]', '', _fold(s).replace("'", ''))
    base = clean(last) or 'oqituvchi'
    ch = ''
    m = re.search(r'[A-Za-zА-Яа-я]', initials or '')
    if m:
        ch = clean(m.group())[:1]
    base = f'{base}.{ch}' if ch else base
    uname, n = base, 2
    while User.objects.filter(username=uname).exists():
        uname, n = f'{base}{n}', n + 1
    return uname


@transaction.atomic
def commit(org, user, parsed, mapping, date_from=None, date_to=None, title=None):
    """Moslangan qatorlarni bazaga yozadi.

    Qayta import qilish xavfsiz: shu oydagi jadvalning FAQAT import qilinayotgan
    guruhlariga tegishli eski yozuvlari o'chirilib, yangisi yoziladi. Boshqa
    guruhlar (masalan solver tuzgan qismi) tegilmaydi.
    """
    from scheduling.views import _sync_lesson_journal   # aylanma importdan qochish

    sheets, new_subjects, new_teachers = resolve(
        org, parsed, mapping, date_from, date_to)

    # 1) Yetishmagan fanlar.
    # `Subject` da `unique_together = ['organization', 'code']` — `code` bo'sh
    # qoldirilsa IKKINCHI fan yaratishda unikal cheklov buziladi, shuning uchun
    # har biriga "IMP-NNN" kodi beriladi.
    created_subjects = {}
    used = set(Subject.objects.filter(organization=org, code__startswith='IMP-')
               .values_list('code', flat=True))
    seq = 1
    for name in new_subjects:
        while f'IMP-{seq:03d}' in used:
            seq += 1
        code = f'IMP-{seq:03d}'
        used.add(code)
        s = Subject.objects.create(organization=org, name=name[:255], code=code)
        created_subjects[_norm_name(name)] = s

    # 2) Yetishmagan o'qituvchilar (User + Teacher)
    from accounts.models import User
    created_teachers = {}
    for raw in new_teachers:
        last, initials = _split_name(raw)
        u = User.objects.create(
            username=_make_username(last, initials),
            last_name=last[:150], first_name=initials[:30],
            role='teacher', organization=org,
        )
        u.set_unusable_password()        # parolni admin keyin generatsiya qiladi
        u.save(update_fields=['password'])
        created_teachers[_surname(raw)] = Teacher.objects.create(
            user=u, organization=org)

    # 3) Qatorlarni OY bo'yicha ajratamiz.
    # `Schedule` da `unique_together = ['organization', 'month', 'year']` —
    # ya'ni bitta jadval bitta oyga tegishli. Yuklanayotgan oraliq ikki oyga
    # tushsa (masalan 25.06–05.07), har oy uchun alohida jadval yoziladi.
    by_month = {}
    for sh in sheets:
        if sh['skipped']:
            continue
        for it in sh['items']:
            if it['error']:
                continue
            by_month.setdefault((it['date'].year, it['date'].month), []) \
                    .append((sh, it))
    if not by_month:
        return {'created': 0, 'removed': 0, 'schedules': [],
                'new_subjects': 0, 'new_teachers': 0, 'conflicts': [],
                'message': 'Tanlangan oraliqda saqlanadigan qator topilmadi.'}

    gids = [sh['group'].id for sh in sheets if not sh['skipped']]
    total_removed, all_objs, out_schedules = 0, [], []

    for (year, month), pairs in sorted(by_month.items()):
        dates = [it['date'] for _, it in pairs]
        d_from, d_to = min(dates), max(dates)

        schedule, _ = Schedule.objects.get_or_create(
            organization=org, month=month, year=year,
            defaults={'title': title or f'{month}/{year} (Excel)',
                      'date_from': d_from, 'date_to': d_to,
                      'status': 'draft', 'generated_by': user},
        )
        changed = []
        if schedule.date_from > d_from:
            schedule.date_from, _ = d_from, changed.append('date_from')
        if schedule.date_to < d_to:
            schedule.date_to, _ = d_to, changed.append('date_to')
        if changed:
            schedule.save(update_fields=changed)

        # Qayta yuklash xavfsiz bo'lishi uchun FAQAT shu guruhlarning SHU
        # ORALIQDAGI eski darslari o'chiriladi — oyning qolgan kunlari va
        # boshqa guruhlar (masalan solver tuzgan qismi) tegilmaydi.
        total_removed += ScheduleEntry.objects.filter(
            schedule=schedule, group_id__in=gids,
            date__gte=d_from, date__lte=d_to).delete()[0]

        objs = []
        for sh, it in pairs:
            subj = it['subject'] or created_subjects.get(
                _norm_name(it['subject_raw']))
            if subj is None:
                continue
            teacher = it['teacher']
            if teacher is None and not it['vacant']:
                teacher = created_teachers.get(_surname(it['teacher_raw']))
            objs.append(ScheduleEntry(
                schedule=schedule, teacher=teacher, group=sh['group'],
                subject=subj, lesson_type=it['lesson_type'],
                room=it['room'] if it['lesson_type'] != 'field' else None,
                building=it['room'].building if it['room'] else None,
                para=it['para'], date=it['date'],
            ))
        ScheduleEntry.objects.bulk_create(objs, batch_size=500)
        all_objs += objs
        out_schedules.append({'id': schedule.id, 'month': month, 'year': year,
                              'created': len(objs)})

    # MAJBURIY: busiz o'qituvchining "Bugungi darslarim" sahifasi bo'sh qoladi
    # (`errors.md` 10-band — haqiqiy production hodisasi).
    _sync_lesson_journal(all_objs)

    return {
        'schedules': out_schedules,
        'created': len(all_objs),
        'removed': total_removed,
        'new_subjects': len(created_subjects),
        'new_teachers': len(created_teachers),
        'conflicts': find_conflicts(sheets),
    }


def find_conflicts(sheets):
    """O'qituvchi va guruh to'qnashuvlari — solver bilan BIR XIL qoida.

    O'qituvchi: (teacher, sana, boshlanish, tugash) — `para_id` bo'yicha EMAS,
    chunki turli smenaning paralari bir xil vaqtga to'g'ri kelishi mumkin
    (`schedule-generation.md` dagi haqiqiy bug).
    """
    by_teacher, by_group, out = {}, {}, []
    for sh in sheets:
        if sh.get('skipped'):
            continue
        for it in sh['items']:
            if it['error'] or not it['para']:
                continue
            gk = (sh['group'].id, it['date'], it['para'].id)
            if gk in by_group:
                out.append(f"{sh['sheet']} {it['excel_row']}-qator: guruh "
                           f"{it['date']} kuni {it['para'].name} da band")
            by_group[gk] = True

            if it['teacher'] is None:
                continue
            tk = (it['teacher'].id, it['date'],
                  it['para'].start_time, it['para'].end_time)
            if tk in by_teacher:
                out.append(f"{sh['sheet']} {it['excel_row']}-qator: o'qituvchi "
                           f"{it['teacher'].user.last_name} {it['date']} kuni "
                           f"{it['para'].start_time:%H:%M} da band")
            by_teacher[tk] = True
    return out
