from django.db import connection
from django.test import TestCase
from core.test_helpers import create_test_interactive_user
from individual.models import (
    Individual,
    IndividualDataSource,
    IndividualDataSourceUpload,
    IndividualDataUploadRecords,
)
from individual.workflows.base_individual_update import process_update_individuals_workflow, update_sql
from individual.workflows.individual_update_valid import (
    _create_kyc_history_records,
)
from individual.tests.test_helpers import create_test_village, create_individual
from opensearch_reports.service import BaseSyncDocument
from unittest.mock import patch
import uuid
from unittest import skipIf


class ProcessUpdateIndividualsWorkflowTest(TestCase):

    def test_changed_bank_with_blank_provider_code_clears_stale_provider_code(self):
        """A KYC bank replacement must not retain a code for the previous bank."""
        expected_sql = """WHEN NULLIF(BTRIM(f.\"Json_ext\"->>'bank'), '') IS NOT NULL
                                AND NULLIF(BTRIM(f.\"Json_ext\"->>'bank'), '') IS DISTINCT FROM
                                    NULLIF(BTRIM(individual_individual.\"Json_ext\"->>'bank'), '')
                            THEN NULLIF(BTRIM(f.\"Json_ext\"->>'payment_provider_code'), '')"""

        self.assertEqual(update_sql.count(expected_sql), 2)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Patch methods already tested separately
        cls.validate_headers_patcher = patch(
            "individual.workflows.utils.BasePythonWorkflowExecutor.validate_dataframe_headers",
            lambda self, is_update: None
        )
        cls.validate_headers_patcher.start()

        cls.doc_update_patcher = patch.object(BaseSyncDocument, "update")
        cls.doc_update_patcher.start()

        cls.schema_patcher = patch("individual.apps.IndividualConfig.individual_schema", "{}")
        cls.schema_patcher.start()

    @classmethod
    def tearDownClass(cls):
        patch.stopall()
        super().tearDownClass()

    def setUp(self):
        self.user = create_test_interactive_user(username='Admin')
        self.user_uuid = self.user.id

        individual1_dict = {
            'first_name': 'Foo 1',
            'last_name': 'Bar',
            'json_ext': {'national_id': 'NID-KEEP'},
        }
        self.individual1 = create_individual(self.user.username, individual1_dict)

        individual2_dict = {
            'first_name': 'Foo 2',
            'last_name': 'Baz',
            'json_ext': {},
        }
        self.individual2 = create_individual(self.user.username, individual2_dict)

        self.upload = IndividualDataSourceUpload(
            source_name='csv',
            source_type='update',
            status="PENDING",
        )
        self.upload.save(user=self.user)
        self.upload_uuid = self.upload.id

        upload_record = IndividualDataUploadRecords(
            data_upload=self.upload,
            workflow='update workflow',
            json_ext={"group_aggregation_column": None}
        )
        upload_record.save(user=self.user)

        self.village = create_test_village({
            'name': 'McLean',
            'code': 'VwA',
        })
        self.individual1_updated_first_name = "John"
        self.valid_data_source = IndividualDataSource(
            upload_id=self.upload_uuid,
            json_ext={
                "ID": str(self.individual1.id),
                "first_name": self.individual1_updated_first_name,
                "last_name": "Doe",
                "dob": "1980-01-01",
                "location_name": self.village.name,
                "location_code": self.village.code,
            }
        )
        self.valid_data_source.save(user=self.user)

        self.individual2_updated_first_name = "Jane"
        self.invalid_data_source = IndividualDataSource(
            upload_id=self.upload_uuid,
            json_ext={
                "ID": str(uuid.uuid4()),
                "first_name": self.individual2_updated_first_name,
            }
        )
        self.invalid_data_source.save(user=self.user)

    @patch('individual.apps.IndividualConfig.enable_maker_checker_for_individual_update', False)
    @skipIf(
        connection.vendor != "postgresql",
        "Skipping tests due to implementation usage of validate_json_schema, which is a postgres specific extension."
    )
    def test_process_update_individuals_workflow_successful_execution(self):
        process_update_individuals_workflow(self.user_uuid, self.upload_uuid)

        upload = IndividualDataSourceUpload.objects.get(id=self.upload_uuid)

        # Check that the status is 'FAIL' due to the entry with invalid ID
        self.assertEqual(upload.status, "FAIL")
        self.assertIsNotNone(upload.error)
        errors = upload.error['errors']
        self.assertIn("Invalid entries", errors['error'])

        # Check that the correct failing entries are logged in the error field
        error_key = "failing_entries_invalid_id"
        self.assertIn(error_key, errors)
        self.assertIn(str(self.invalid_data_source.id), errors[error_key]['uuids'])
        self.assertNotIn(str(self.valid_data_source.id), errors[error_key]['uuids'])

        # individual_id should not be assigned for any data sources
        data_entries = IndividualDataSource.objects.filter(upload_id=self.upload_uuid)
        for entry in data_entries:
            self.assertIsNone(entry.individual_id)

        # individual data should not be updated
        individual1_from_db = Individual.objects.get(id=self.individual1.id)
        self.assertNotEqual(individual1_from_db.first_name, self.individual1_updated_first_name)

        individual2_from_db = Individual.objects.get(id=self.individual2.id)
        self.assertNotEqual(individual2_from_db.first_name, self.individual2_updated_first_name)

    def test_kyc_history_records_capture_raw_sql_old_and_new_values(self):
        self.individual1.json_ext.update({
            "account_number": "001234",
            "bank": "Old Bank",
        })
        self.individual1.save(user=self.user)
        previous = Individual.objects.get(id=self.individual1.id)

        Individual.objects.filter(id=self.individual1.id).update(
            json_ext={
                "national_id": "NID-NEW",
                "account_number": "009876",
                "bank": "New Bank",
            },
        )

        _create_kyc_history_records({previous.id: previous}, self.user)

        history_model = Individual.history.model
        baseline = history_model.objects.get(
            id=self.individual1.id,
            history_change_reason="KYC audit baseline",
        )
        updated = history_model.objects.get(
            id=self.individual1.id,
            history_change_reason="KYC details update",
        )
        self.assertEqual(baseline.json_ext["account_number"], "001234")
        self.assertEqual(updated.json_ext["account_number"], "009876")
        self.assertEqual(baseline.json_ext["national_id"], "NID-KEEP")
        self.assertEqual(updated.json_ext["national_id"], "NID-NEW")
        self.assertEqual(updated.history_user_id, self.user.id)

    @patch('individual.apps.IndividualConfig.enable_maker_checker_for_individual_update', False)
    @skipIf(
        connection.vendor != "postgresql",
        "Skipping tests due to implementation usage of validate_json_schema, which is a postgres specific extension."
    )
    def test_process_update_individuals_workflow_with_all_valid_entries(self):
        # Update invalid entry in IndividualDataSource to valid data
        self.invalid_data_source.json_ext = {
            "ID": str(self.individual2.id),
            "first_name": self.individual2_updated_first_name,
            "location_name": None,
            "location_code": None,
        }
        self.invalid_data_source.save(user=self.user)

        process_update_individuals_workflow(self.user_uuid, self.upload_uuid)

        upload = IndividualDataSourceUpload.objects.get(id=self.upload_uuid)

        self.assertEqual(upload.status, "SUCCESS", upload.error)
        self.assertEqual(upload.error, {})

        # Verify that individual IDs have been assigned to data entries in IndividualDataSource
        data_entries = IndividualDataSource.objects.filter(upload_id=self.upload_uuid)
        for entry in data_entries:
            self.assertIsNotNone(entry.individual_id)

        # individual data should be updated
        individual1_from_db = Individual.objects.get(id=self.individual1.id)
        self.assertEqual(individual1_from_db.first_name, self.individual1_updated_first_name)
        self.assertEqual(individual1_from_db.location.name, self.village.name)
        self.assertEqual(individual1_from_db.json_ext['national_id'], 'NID-KEEP')

        individual2_from_db = Individual.objects.get(id=self.individual2.id)
        self.assertEqual(individual2_from_db.first_name, self.individual2_updated_first_name)
        self.assertIsNone(individual2_from_db.location)

    @patch('individual.apps.IndividualConfig.enable_maker_checker_for_individual_update', True)
    def test_process_update_individuals_workflow_with_maker_checker_enabled(self):
        # Update invalid entry in IndividualDataSource to valid data
        self.invalid_data_source.json_ext = {
            "ID": str(self.individual2.id),
            "first_name": "Jane",
            "location_name": None,
            "location_code": None,
        }
        self.invalid_data_source.save(user=self.user)

        process_update_individuals_workflow(self.user_uuid, self.upload_uuid)

        upload = IndividualDataSourceUpload.objects.get(id=self.upload_uuid)

        self.assertEqual(upload.status, "WAITING_FOR_VERIFICATION")
        self.assertEqual(upload.error, {})

        # Verify that individual IDs not yet assigned to data entries in IndividualDataSource
        data_entries = IndividualDataSource.objects.filter(upload_id=self.upload_uuid)
        for entry in data_entries:
            self.assertIsNone(entry.individual_id)

        # individual data should not be updated
        individual1_from_db = Individual.objects.get(id=self.individual1.id)
        self.assertNotEqual(individual1_from_db.first_name, self.individual1_updated_first_name)

        individual2_from_db = Individual.objects.get(id=self.individual2.id)
        self.assertNotEqual(individual2_from_db.first_name, self.individual2_updated_first_name)
