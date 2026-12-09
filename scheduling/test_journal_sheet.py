"""Elektron jurnal: tinglovchi import + jurnal varag'i + davomat (LMS tinglovchilari)."""
import datetime
import io
from unittest import mock

import openpyxl
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework.test import APITestCase

from academic.models import (Group, Student, Subject, Shift, Para, Major, Curriculum,
                             CurriculumBlock, CurriculumSubject)
from accounts.models import User
from organizations.models import Organization
from scheduling.models import Teacher, LessonJournal, LessonAttendance, GroupSubject
from scheduling.kpi_client import KPIError


def _xlsx(rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return SimpleUploadedFile('t.xlsx', buf.getvalue())


class JournalSheetTests(APITestCase):
    def setUp(self):
        self.org = Organization.objects.create(name='Org', slug='org')
        self.admin = User.objects.create_user('adm', password='x', role='edu_admin', organization=self.org)
        tu = User.objects.create_user('tch', password='x', role='teacher', organization=self.org,
                                      first_name='Ali', last_name='Valiyev')
        self.teacher = Teacher.objects.create(user=tu, organization=self.org)
        self.group = Group.objects.create(organization=self.org, name='G-1',
                                          start_date=datetime.date(2026, 11, 1))
        self.subject = Subject.objects.create(organization=self.org, name='Fan', code='F1')
        shift = Shift.objects.create(organization=self.org, name='S',
                                     start_time=datetime.time(8, 0), end_time=datetime.time(14, 0))
        self.para = Para.objects.create(shift=shift, name='1-para', order=1,
                                        start_time=datetime.time(8, 30), end_time=datetime.time(10, 0))

    def _journal(self, date):
        return LessonJournal.objects.create(
            teacher=self.teacher, group=self.group, subject=self.subject,
            para=self.para, date=date, lesson_type='lecture')

    def test_upload_students_with_header(self):
        self.client.force_authenticate(self.admin)
        f = _xlsx([
            ['T/r', 'Familiyasi va ismi', "Tug'ilgan yili", "Ma'lumoti", 'Lavozimi'],
            [1, 'Yakubov Amantay', '22.07.1986', 'Bakalavr', 'Direktor'],
            [2, 'Nurmanov Aydos', 1989, 'Magistr', ''],
            [3, None, None, None, None],
        ])
        r = self.client.post('/api/v1/students/upload/', {'group': self.group.id, 'file': f}, format='multipart')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.data['created'], 2)
        s = Student.objects.get(full_name='Yakubov Amantay')
        self.assertEqual(s.birth_year, 1986)
        self.group.refresh_from_db()
        self.assertEqual(self.group.student_count, 2)

    def test_sheet_and_attendance_without_kpi(self):
        st = Student.objects.create(group=self.group, order=1, full_name='Aka Uka')
        st2 = Student.objects.create(group=self.group, order=2, full_name='Bek Cek')
        j = self._journal(timezone.localdate())
        self.client.force_authenticate(self.teacher.user)
        with mock.patch('scheduling.views.fetch_attendance', side_effect=KPIError('o\'chiq')):
            r = self.client.get(f'/api/v1/lesson-journal/{j.id}/attendance/')
            self.assertEqual(r.status_code, 200, r.content)
            self.assertEqual(len(r.data['students']), 2)
            self.assertEqual(r.data['kpi_error'], "o'chiq")
            r = self.client.post(f'/api/v1/lesson-journal/{j.id}/attendance/',
                                 {'present_ids': [st.id]}, format='json')
            self.assertEqual(r.status_code, 200, r.content)
            r = self.client.post(f'/api/v1/lesson-journal/{j.id}/attendance/',
                                 {'present_ids': ['x']}, format='json')
            self.assertEqual(r.status_code, 400)
        self.assertTrue(LessonAttendance.objects.get(journal=j, student=st).marked_present)
        self.assertFalse(LessonAttendance.objects.get(journal=j, student=st2).marked_present)

        r = self.client.get(f'/api/v1/lesson-journal/sheet/?group={self.group.id}&subject={self.subject.id}')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.data['total_hours'], 2)
        self.assertTrue(r.data['students'][0]['attendance'][str(j.id)]['present']
                        if str(j.id) in r.data['students'][0]['attendance']
                        else r.data['students'][0]['attendance'][j.id]['present'])

    def test_reviewer_sees_sheets_teacher_scoped(self):
        self._journal(timezone.localdate())
        self.client.force_authenticate(self.admin)
        r = self.client.get('/api/v1/lesson-journal/sheets/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data[0]['lessons'], 1)
        other = User.objects.create_user('t2', password='x', role='teacher', organization=self.org)
        Teacher.objects.create(user=other, organization=self.org)
        self.client.force_authenticate(other)
        r = self.client.get('/api/v1/lesson-journal/sheets/')
        self.assertEqual(r.data, [])

    def test_sheet_excel(self):
        Student.objects.create(group=self.group, order=1, full_name='Aka Uka')
        self._journal(timezone.localdate())
        self.client.force_authenticate(self.admin)
        r = self.client.get(f'/api/v1/lesson-journal/sheet-excel/?group={self.group.id}&subject={self.subject.id}')
        self.assertEqual(r.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(r.content))
        self.assertEqual(wb.sheetnames, ['Tinglovchilar', 'Davomat', 'Mavzular'])
        self.assertEqual(wb['Tinglovchilar']['B5'].value, 'Aka Uka')
        r = self.client.get('/api/v1/lesson-journal/sheet-excel/')
        self.assertEqual(r.status_code, 400)

    def test_modules_from_curriculum(self):
        major = Major.objects.create(organization=self.org, name='Yonalish', code='M1')
        self.group.major = major
        self.group.save()
        cur = Curriculum.objects.create(major=major, name='Reja')
        blk = CurriculumBlock.objects.create(curriculum=cur, order=1, name='Umumiy')
        cs = CurriculumSubject.objects.create(block=blk, subject=self.subject, order=1,
                                              lecture_hours=2, practice_hours=2)
        GroupSubject.objects.create(curriculum_subject=cs, group=self.group, teacher=self.teacher)
        self.client.force_authenticate(self.admin)
        r = self.client.get(f'/api/v1/lesson-journal/modules/?group={self.group.id}')
        self.assertEqual(r.status_code, 200, r.content)
        sub = r.data['blocks'][0]['subjects'][0]
        self.assertEqual((sub['number'], sub['hours'], sub['teacher'], sub['pages']),
                         ('1.1', 4, 'Ali Valiyev', '1 - 2'))
        self.assertEqual(r.data['total_hours'], 4)
        self.group.major = None
        self.group.save()
        r = self.client.get(f'/api/v1/lesson-journal/modules/?group={self.group.id}')
        self.assertEqual(r.status_code, 400)
