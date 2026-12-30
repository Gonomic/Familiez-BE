"""Opt-in tests for person dates on a local humans test database."""

import ipaddress
import os
import unittest
import uuid
from datetime import date


@unittest.skipUnless(os.getenv("FAMILIEZ_RUN_DB_TESTS") == "1", "Requires a local test database")
class PersonDateValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import pymysql

        host = os.environ["DEV_DB_HOST"]
        database = os.environ["DEV_DB_NAME"]
        if database != "humans" or not (host == "localhost" or ipaddress.ip_address(host).is_loopback):
            raise RuntimeError("Refusing to test outside a local humans database")
        cls.connection = pymysql.connect(
            host=host,
            port=int(os.environ["DEV_DB_PORT"]),
            user=os.environ["DEV_DB_USER"],
            password=os.environ["DEV_DB_PASSWORD"],
            database=database,
            autocommit=True,
            connect_timeout=5,
        )
        cls.addClassCleanup(cls.connection.close)
        with cls.connection.cursor() as cursor:
            cursor.execute("SELECT DATABASE()")
            if cursor.fetchone()[0] != "humans":
                raise RuntimeError("Unexpected database")

    def setUp(self):
        self.family = f"Chronology{uuid.uuid4().hex[:12]}"
        self.birth = date(1900, 1, 1)
        with self.connection.cursor() as cursor:
            cursor.execute(
                """INSERT INTO humans.persons (PersonGivvenName, PersonFamilyName, PersonDateOfBirth,
                       PersonPlaceOfBirth, PersonIsMale, PersonDateOfBirthStatus)
                   VALUES ('Original', %s, %s, 'Testplaats', 0, 1)""",
                (self.family, self.birth),
            )
            self.person_id = cursor.lastrowid

        death = date(1899, 12, 31)
        self.invalid_person = ("Invalid", self.family, self.birth, "Testplaats", death, None, 1)
        self.invalid_parent = (
            self.person_id, 1, "Parent", self.family, self.birth, "Testplaats", death, None, None, None, None
        )

    def tearDown(self):
        with self.connection.cursor() as cursor:
            cursor.execute(
                """DELETE r FROM humans.relations r JOIN humans.persons p
                    ON p.PersonID IN (r.RelationPerson, r.RelationWithPerson)
                   WHERE p.PersonFamilyName = %s""",
                (self.family,),
            )
            cursor.execute("DELETE FROM humans.persons WHERE PersonFamilyName = %s", (self.family,))

    def _call(self, procedure, args):
        with self.connection.cursor() as cursor:
            placeholders = ", ".join(["%s"] * len(args))
            cursor.execute(f"CALL {procedure}({placeholders})", args)
            row = cursor.fetchone()
            result = dict(zip((col[0] for col in cursor.description), row)) if row else {}
            while cursor.nextset():
                cursor.fetchall()
            return result

    def _people(self):
        with self.connection.cursor() as cursor:
            cursor.execute(
                """SELECT PersonID, PersonGivvenName, PersonDateOfBirth, PersonDateOfDeath, Timestamp
                   FROM humans.persons WHERE PersonFamilyName = %s ORDER BY PersonID""",
                (self.family,),
            )
            return cursor.fetchall()

    def _assert_rejected(self, procedure, *args):
        before = self._people()
        result = self._call(procedure, args)
        self.assertEqual(result.get("CompletedOk"), 1)
        self.assertEqual(self._people(), before)
        if procedure == "ChangePerson_v2" or procedure.startswith("AddNewParentToChild"):
            self.assertEqual(result["Result"], 400)
            self.assertTrue(result["ErrorMessage"])
        return result

    def test_add_person_v2_rejects_earlier_death(self):
        result = self._assert_rejected("AddPerson_v2", None, *self.invalid_person, None, None, None, 1, 1)
        self.assertIsNone(result["PersonID"])

    def test_change_person_v2_rejects_earlier_death(self):
        self._assert_rejected("ChangePerson_v2", self.person_id, *self.invalid_person, None, None, None, 1, 1)

    def test_add_person_rejects_earlier_death(self):
        self._assert_rejected("AddPerson", None, *self.invalid_person, None, None, None, 1, 1)

    def test_change_person_rejects_earlier_death(self):
        self._assert_rejected("ChangePerson", self.person_id, *self.invalid_person, None, None, None, 1, 1)

    def test_change_person_persists_both_dates_when_correcting_the_birth_date(self):
        corrected = date(1899, 12, 31)
        self._call(
            "ChangePerson",
            (self.person_id, "Corrected", self.family, corrected, "Testplaats", corrected, None, 1,
             None, None, None, 1, 1),
        )
        self.assertEqual(self._people()[0][2:4], (corrected, corrected))

    def test_add_details_rejects_earlier_death(self):
        self._assert_rejected("AddPersonDetails", *self.invalid_person, None, self._people()[0][-1], *([None] * 6))

    def test_insert_details_rejects_earlier_death(self):
        self._assert_rejected("InsertPersonDetails", *self.invalid_person, None, *([None] * 6))

    def test_update_details_rejects_earlier_death(self):
        timestamp = self._people()[0][-1]
        self._assert_rejected("UpdatePersonDetails", self.person_id, *self.invalid_person, None, timestamp, *([None] * 6))

    def test_add_parent_rejects_earlier_death(self):
        result = self._assert_rejected("AddNewParentToChild", *self.invalid_parent)
        self.assertIsNone(result["NewPersonID"])

    def test_add_parent_v2_rejects_earlier_death(self):
        result = self._assert_rejected("AddNewParentToChild_v2", *self.invalid_parent, 1, 1, None)
        self.assertIsNone(result["NewPersonID"])

    def test_v2_allows_equal_and_missing_dates(self):
        cases = [(self.birth, self.birth), (self.birth, None)]
        with self.connection.cursor() as cursor:
            cursor.execute(
                """SELECT IS_NULLABLE FROM information_schema.COLUMNS
                   WHERE TABLE_SCHEMA = 'humans' AND TABLE_NAME = 'persons' AND COLUMN_NAME = 'PersonDateOfBirth'"""
            )
            if cursor.fetchone()[0] == "YES":
                cases.append((None, self.birth))

        for birth, death in cases:
            with self.subTest(birth=birth, death=death):
                person = ("Valid", self.family, birth, "Testplaats", death, None, 1, None, None, None, 1, 1)
                added = self._call("AddPerson_v2", (None, *person))
                self.assertEqual(added["CompletedOk"], 0)
                self.assertIsNotNone(added["PersonID"])
                changed = self._call("ChangePerson_v2", (self.person_id, *person))
                self.assertEqual(changed["CompletedOk"], 0)
                people = {row[0]: row[2:4] for row in self._people()}
                self.assertEqual(people[added["PersonID"]], (birth, death))
                self.assertEqual(people[self.person_id], (birth, death))

    def test_missing_person_keeps_not_found_result(self):
        result = self._call(
            "ChangePerson_v2",
            (-1, "Missing", self.family, self.birth, "Testplaats", date(1899, 1, 1), None, 0, None, None, None, 1, 1),
        )
        self.assertEqual(result["CompletedOk"], 1)
        self.assertEqual(result["Result"], 404)
