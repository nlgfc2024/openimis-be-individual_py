import logging
import json
import re
import uuid
import zipfile
from xml.etree import ElementTree
import pandas as pd
from pandas import DataFrame
from django.core.files.uploadedfile import InMemoryUploadedFile
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Prefetch
from openpyxl import load_workbook

from calculation.services import get_calculation_object
from core.models import User
from core.services import BaseService
from core.signals import register_service_signal
from django.apps import apps
# from django.utils.translation import gettext as _
from django.db.models import Q, Count
from individual.apps import IndividualConfig
from individual.data_source import (
    DATA_SOURCE_FIELD,
    KYC_DETAILS_WORKFLOW_NAME,
    SUPPORTED_KYC_PAYMENT_FIELDS,
    all_payment_details_fields,
    has_payment_details_columns,
    normalize_kyc_dataframe_headers,
    normalize_kyc_header,
    payment_details_fields,
    payment_details_text_fields,
)
from individual.models import (
    Individual,
    IndividualDataSource,
    GroupIndividual,
    Group,
    IndividualDataUploadRecords,
    IndividualDataSourceUpload
)
from individual.utils import (
    load_dataframe,
    fetch_summary_of_valid_items,
    fetch_summary_of_broken_items
)
from individual.validation import (
    IndividualValidation,
    IndividualDataSourceValidation,
    GroupIndividualValidation,
    GroupValidation, CrateGroupAndMoveIndividualValidation
)
from core.services.utils import check_authentication as check_authentication, output_exception, output_result_success, \
    model_representation
from location.models import Location, LocationManager
from tasks_management.models import Task
from tasks_management.services import UpdateCheckerLogicServiceMixin, CreateCheckerLogicServiceMixin, \
    crud_business_data_builder, DeleteCheckerLogicServiceMixin
from workflow.systems.base import WorkflowHandler
from individual.primary_recipients import (
    authoritative_primary_worker_memberships,
    primary_worker_membership_filter,
)

logger = logging.getLogger(__name__)

SCIENTIFIC_NOTATION = re.compile(r"^[+-]?\d+(?:\.\d+)?[eE][+-]?\d+$")
DECIMAL_ACCOUNT_NUMBER = re.compile(r"^\d+\.\d+$")
INVALID_NUMERIC_EXCEL_CELL = "__INVALID_NUMERIC_EXCEL_CELL__"


def _import_text(value):
    if value is None or pd.isna(value):
        return ""
    return str(value).strip()


def _normalize_import_text(value):
    return " ".join(_import_text(value).split()).casefold()


def _has_import_value(value):
    return bool(_import_text(value))


def _normalize_payment_detail_value(value):
    if value is None:
        return None
    normalized = str(value).strip()
    return normalized or None


def _recipient_identity_summary(individual, national_id=None):
    return {
        "id": str(individual.id),
        "name": " ".join(
            value for value in (individual.first_name, individual.last_name) if value
        ),
        "national_id": national_id or (individual.json_ext or {}).get("national_id"),
    }


def _load_xlsx_with_text_columns(import_file):
    dataframe = _load_with_text_columns(pd.read_excel, import_file)
    import_file.seek(0)
    workbook = load_workbook(import_file, read_only=True, data_only=True)
    # pandas reads the first worksheet by default; inspect that same worksheet
    # when detecting account numbers that Excel stored as numeric values.
    worksheet = workbook.worksheets[0]
    header = [cell.value for cell in next(worksheet.iter_rows(min_row=1, max_row=1), ())]
    try:
        account_number_column = next(
            index for index, value in enumerate(header)
            if normalize_kyc_header(value) == "account_number"
        )
    except (StopIteration, ValueError):
        workbook.close()
        import_file.seek(0)
        return dataframe

    dataframe_account_column = dataframe.columns[account_number_column]
    for row_index, cells in enumerate(worksheet.iter_rows(min_row=2), start=0):
        cell = cells[account_number_column] if account_number_column < len(cells) else None
        if cell and cell.value is not None and cell.data_type not in {"s", "inlineStr"}:
            dataframe.at[row_index, dataframe_account_column] = INVALID_NUMERIC_EXCEL_CELL
    workbook.close()
    import_file.seek(0)
    return dataframe


def _load_xls_with_text_columns(import_file):
    dataframe = _load_with_text_columns(pd.read_excel, import_file)
    if any(normalize_kyc_header(column) == "account_number" for column in dataframe.columns):
        import xlrd

        import_file.seek(0)
        workbook = xlrd.open_workbook(file_contents=import_file.read(), on_demand=True)
        worksheet = workbook.sheet_by_index(0)
        header = worksheet.row_values(0)
        try:
            account_number_column = next(
                index for index, value in enumerate(header)
                if normalize_kyc_header(value) == "account_number"
            )
        except (StopIteration, ValueError):
            workbook.release_resources()
            import_file.seek(0)
            return dataframe
        account_number_text_type = xlrd.XL_CELL_TEXT
        for row_index in range(1, worksheet.nrows):
            cell = worksheet.cell(row_index, account_number_column)
            if cell.ctype not in {xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, account_number_text_type}:
                dataframe.at[row_index - 1, dataframe.columns[account_number_column]] = INVALID_NUMERIC_EXCEL_CELL
        workbook.release_resources()
        import_file.seek(0)
    return dataframe


def _ods_cell_at_column(row, column_index):
    table_namespace = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
    cell_tags = {
        f"{{{table_namespace}}}table-cell",
        f"{{{table_namespace}}}covered-table-cell",
    }
    offset = 0
    for cell in row:
        if cell.tag not in cell_tags:
            continue
        repeat = int(cell.get(f"{{{table_namespace}}}number-columns-repeated", "1"))
        if offset <= column_index < offset + repeat:
            return cell
        offset += repeat
    return None


def _mark_numeric_ods_account_cells(dataframe, import_file):
    table_namespace = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
    office_namespace = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
    text_namespace = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
    namespaces = {
        "table": table_namespace,
        "office": office_namespace,
        "text": text_namespace,
    }
    import_file.seek(0)
    with zipfile.ZipFile(import_file) as ods_file:
        root = ElementTree.fromstring(ods_file.read("content.xml"))

    table = root.find(".//table:table", namespaces)
    if table is None:
        import_file.seek(0)
        return dataframe
    rows = table.findall("./table:table-row", namespaces)
    if not rows:
        import_file.seek(0)
        return dataframe

    header_row = rows[0]
    account_number_column = None
    column_index = 0
    for cell in header_row:
        if cell.tag not in {
            f"{{{table_namespace}}}table-cell",
            f"{{{table_namespace}}}covered-table-cell",
        }:
            continue
        repeat = int(cell.get(f"{{{table_namespace}}}number-columns-repeated", "1"))
        text = " ".join(
            part.text or ""
            for part in cell.findall(".//text:p", namespaces)
        ).strip()
        if normalize_kyc_header(text) == "account_number":
            account_number_column = column_index
            break
        column_index += repeat

    if account_number_column is None or account_number_column >= len(dataframe.columns):
        import_file.seek(0)
        return dataframe

    dataframe_column = dataframe.columns[account_number_column]
    dataframe_row = 0
    for row in rows[1:]:
        repeat_rows = int(row.get(f"{{{table_namespace}}}number-rows-repeated", "1"))
        cell = _ods_cell_at_column(row, account_number_column)
        if cell is not None:
            value_type = cell.get(f"{{{office_namespace}}}value-type")
            has_value = bool(
                cell.get(f"{{{office_namespace}}}value")
                or any(
                    (paragraph.text or "").strip()
                    for paragraph in cell.findall(".//text:p", namespaces)
                )
            )
            if value_type in {"float", "currency", "percentage"} and has_value:
                for row_index in range(dataframe_row, min(dataframe_row + repeat_rows, len(dataframe))):
                    dataframe.at[row_index, dataframe_column] = INVALID_NUMERIC_EXCEL_CELL
        dataframe_row += repeat_rows
        if dataframe_row >= len(dataframe):
            break
    import_file.seek(0)
    return dataframe


def _load_ods_with_text_columns(import_file):
    dataframe = _load_with_text_columns(pd.read_excel, import_file)
    return _mark_numeric_ods_account_cells(dataframe, import_file)


class IndividualService(BaseService, UpdateCheckerLogicServiceMixin, DeleteCheckerLogicServiceMixin):
    _task_is_shared = True

    @register_service_signal('individual_service.create')
    def create(self, obj_data):
        try:
            self._protect_payment_details(obj_data, creating=True)
        except ValidationError as exc:
            return output_exception(
                model_name=self.OBJECT_TYPE.__name__,
                method="create",
                exception=exc,
            )
        return super().create(obj_data)

    def create_update_task(self, obj_data):
        try:
            with transaction.atomic():
                self._protect_payment_details(obj_data, for_task=True)
                self._update_json_ext(obj_data)
                return super().create_update_task(obj_data)
        except ValidationError as exc:
            return output_exception(
                model_name=self.OBJECT_TYPE.__name__,
                method="create_update_task",
                exception=exc,
            )

    @register_service_signal('individual_service.update')
    def update(self, obj_data):
        try:
            with transaction.atomic():
                self._protect_payment_details(obj_data)
                self._update_json_ext(obj_data)
                return super().update(obj_data)
        except ValidationError as exc:
            return output_exception(
                model_name=self.OBJECT_TYPE.__name__,
                method="update",
                exception=exc,
            )

    def _protect_payment_details(self, obj_data, creating=False, for_task=False):
        if not obj_data:
            return

        has_json_ext = "json_ext" in obj_data
        incoming = obj_data.get("json_ext")
        if incoming is None:
            incoming = {}
        elif not isinstance(incoming, dict):
            raise ValidationError("Individual jsonExt must be an object.")

        payment_fields = SUPPORTED_KYC_PAYMENT_FIELDS
        if creating:
            if any(
                _has_import_value(incoming.get(field))
                or _has_import_value(obj_data.get(field))
                for field in payment_fields
            ):
                raise ValidationError(
                    "Payment details can only be set through the Python KYC Details workflow."
                )
            for field in payment_fields:
                obj_data.pop(field, None)
            if has_json_ext:
                obj_data["json_ext"] = incoming
            return

        if not has_json_ext and not any(field in obj_data for field in payment_fields):
            return

        individual = Individual.objects.select_for_update().filter(
            id=obj_data.get("id"),
        ).first()
        if individual is None:
            for field in payment_fields:
                requested_values = []
                if field in incoming:
                    requested_values.append(incoming[field])
                if field in obj_data:
                    requested_values.append(obj_data[field])
                if for_task and any(
                    _normalize_payment_detail_value(value) is not None
                    for value in requested_values
                ):
                    raise ValidationError(
                        "Payment details cannot be changed without a valid Individual."
                    )
                incoming.pop(field, None)
                obj_data.pop(field, None)
            if has_json_ext:
                obj_data["json_ext"] = incoming
            return
        current = individual.json_ext if isinstance(individual.json_ext, dict) else {}
        for field in payment_fields:
            requested_values = []
            if field in incoming:
                requested_values.append(incoming[field])
            if field in obj_data:
                requested_values.append(obj_data[field])
            if for_task and any(
                _normalize_payment_detail_value(value)
                != _normalize_payment_detail_value(current.get(field))
                for value in requested_values
            ):
                raise ValidationError(
                    "Payment details can only be changed through the Python KYC Details workflow."
                )
            incoming.pop(field, None)
            obj_data.pop(field, None)

        if has_json_ext and not for_task:
            for field in payment_fields:
                if field in current:
                    incoming[field] = current[field]
        if has_json_ext:
            obj_data["json_ext"] = incoming

    @register_service_signal('individual_service.delete')
    def delete(self, obj_data):
        return super().delete(obj_data)

    @register_service_signal('individual_service.undo_delete')
    @check_authentication
    def undo_delete(self, obj_data):
        try:
            with transaction.atomic():
                self.validation_class.validate_undo_delete(obj_data)
                obj_ = self.OBJECT_TYPE.objects.filter(id=obj_data['id']).first()
                obj_.is_deleted = False
                obj_.save(user=self.user)
                return {
                    "success": True,
                    "message": "Ok",
                    "detail": "Undo Delete",
                }
        except Exception as exc:
            return output_exception(model_name=self.OBJECT_TYPE.__name__, method="undo_delete", exception=exc)

    def _update_json_ext(self, obj_data):
        if not obj_data or 'json_ext' not in obj_data or 'location_id' not in obj_data:
            return

        json_ext = obj_data['json_ext']
        if not json_ext:
            return

        location_id = obj_data['location_id']
        if location_id:
            location = Location.objects.get(id=location_id)
            json_ext['location_str'] = str(location)
        else:
            json_ext['location_str'] = None

        obj_data['json_ext'] = json_ext

    OBJECT_TYPE = Individual

    def __init__(self, user, validation_class=IndividualValidation):
        super().__init__(user, validation_class)


class IndividualDataSourceService(BaseService):
    @register_service_signal('individual_data_source_service.create')
    def create(self, obj_data):
        return super().create(obj_data)

    @register_service_signal('individual_data_source_service.update')
    def update(self, obj_data):
        return super().update(obj_data)

    @register_service_signal('individual_data_source_service.delete')
    def delete(self, obj_data):
        return super().delete(obj_data)

    OBJECT_TYPE = IndividualDataSource

    def __init__(self, user, validation_class=IndividualDataSourceValidation):
        super().__init__(user, validation_class)


class GroupService(
    BaseService,
    CreateCheckerLogicServiceMixin,
    UpdateCheckerLogicServiceMixin,
    DeleteCheckerLogicServiceMixin
):
    OBJECT_TYPE = Group
    _task_is_shared = True

    def __init__(self, user, validation_class=GroupValidation):
        super().__init__(user, validation_class)

    @check_authentication
    @register_service_signal('group_service.create')
    def create(self, obj_data):
        try:
            with transaction.atomic():
                individuals_data = obj_data.pop('individuals_data', None)
                result = super().create(obj_data)
                group_id = result.get('data', {}).get('id')

                if not group_id:
                    return result

                if individuals_data:
                    individual_ids = [data["individual_id"] for data in individuals_data]
                    self._update_group_json_ext(group_id, individual_ids)
                    for data in individuals_data:
                        obj_data = {
                            'group_id': group_id,
                            'individual_id': data.get("individual_id"),
                            'role': data.get("role"),
                            'recipient_type': data.get("recipient_type")
                        }
                        service = GroupIndividualService(self.user)
                        service.create(obj_data)
                return result
        except Exception as exc:
            return output_exception(model_name=self.OBJECT_TYPE.__name__, method="create", exception=exc)

    @check_authentication
    @register_service_signal('group_service.update')
    def update(self, obj_data):
        try:
            with transaction.atomic():
                individuals_data = obj_data.pop('individuals_data', None)
                result = super().update(obj_data)

                if not individuals_data:
                    return result

                group_id = obj_data['id']
                assigned_individuals_ids = \
                    GroupIndividual.objects.filter(group_id=group_id).values_list('individual_id', flat=True)

                service = GroupIndividualService(self.user)
                individual_ids = [data['individual_id'] for data in individuals_data]
                group = self._update_group_json_ext(group_id, individual_ids)

                for individual_id in assigned_individuals_ids:
                    if str(individual_id) not in individual_ids:
                        group_individual = GroupIndividual.objects.get(group_id=group_id, individual_id=individual_id)
                        service.delete({'id': group_individual.id})

                for data in individuals_data:
                    if uuid.UUID(data["individual_id"]) not in assigned_individuals_ids:
                        obj_data = {
                            'group_id': group_id,
                            'individual_id': data.get("individual_id"),
                            'role': data.get("role"),
                            'recipient_type': data.get("recipient_type")
                        }
                        service.create(obj_data)

                dict_repr = model_representation(group)
                return output_result_success(dict_representation=dict_repr)
        except Exception as exc:
            return output_exception(model_name=self.OBJECT_TYPE.__name__, method="update", exception=exc)

    @register_service_signal('group_service.delete')
    def delete(self, obj_data):
        # if there ever was a requirement to undo group delete, remember to use members from json_ext, you will avoid
        # adding individuals that had been deleted from the group before group deletion
        with transaction.atomic():
            group_id = obj_data.get('id')
            group_individuals = GroupIndividual.objects.filter(group_id=group_id)
            for group_individual in group_individuals:
                # cant use .delete() on query since it will completely remove instances from db instead of marking
                # them as isDeleted
                group_individual.delete(user=self.user)
            return super().delete(obj_data)

    @transaction.atomic
    def _update_group_json_ext(self, group_id, individual_ids):
        # it makes sure GroupIndividual .save() won't add each individual separately to group json_ext
        # because their ids will be already there
        group = Group.objects.get(id=group_id)
        group_members = {
            str(individual.id): f"{individual.first_name} {individual.last_name}"
            for individual in Individual.objects.filter(id__in=individual_ids)
        }
        group.json_ext["members"] = group_members
        group.save(user=self.user)
        return group


class CreateGroupAndMoveIndividualService(CreateCheckerLogicServiceMixin):
    OBJECT_TYPE = Group
    _task_is_shared = True

    def __init__(self, user, validation_class=CrateGroupAndMoveIndividualValidation):
        self.user = user
        self.validation_class = validation_class

    @check_authentication
    @register_service_signal('create_group_and_move_individual.create')
    def create(self, obj_data):
        try:
            with transaction.atomic():
                self.validation_class.validate_create_group_and_move_individual(self.user, **obj_data)
                group_individual_id = obj_data.pop('group_individual_id')
                group = GroupService(self.user).create(obj_data)
                # return group if it has errors
                if not group['data']:
                    return group
                group_individual = GroupIndividual.objects.filter(id=group_individual_id).first()
                group_id = group['data']['id']
                service = GroupIndividualService(self.user)
                service.update({
                    'group_id': group_id, "id": group_individual_id, "role": group_individual.role
                })
                group_and_individuals_message = {**group, 'detail': group_individual_id}
                return group_and_individuals_message
        except Exception as exc:
            return output_exception(model_name=self.OBJECT_TYPE.__name__, method="create", exception=exc)

    def _business_data_serializer(self, data):
        def serialize(key, value):
            if key == 'group_individual_id':
                group_individual = GroupIndividual.objects.get(id=value)
                return f'{group_individual.individual.first_name} {group_individual.individual.last_name}'
            return value

        serialized_data = crud_business_data_builder(data, serialize)
        # TODO change to group code
        serialized_data['incoming_data']["id"] = 'NEW_GROUP'
        return serialized_data


class GroupIndividualService(BaseService, UpdateCheckerLogicServiceMixin):
    OBJECT_TYPE = GroupIndividual
    _task_is_shared = True

    def __init__(self, user, validation_class=GroupIndividualValidation):
        super().__init__(user, validation_class)

    @register_service_signal('groupindividual_service.create')
    def create(self, obj_data):
        return super().create(obj_data)

    @check_authentication
    @register_service_signal('groupindividual_service.update')
    def update(self, obj_data):
        try:
            with transaction.atomic():
                group_individual_id = obj_data.get('id')
                incoming_group_id = obj_data.get('group_id')
                group_individual = GroupIndividual.objects.filter(id=group_individual_id, is_deleted=False).first()
                if not group_individual:
                    raise ValueError(f"no GroupIndividual found with this id {group_individual_id}")

                if str(group_individual.group.id) == str(incoming_group_id):
                    return super().update(obj_data)

                obj_data.pop('id', None)
                obj_data.pop('recipient_type', None)
                obj_data.pop('role', None)
                result = self.create(obj_data)
                self.delete({'id': group_individual_id})
                return result
        except Exception as exc:
            return output_exception(model_name=self.OBJECT_TYPE.__name__, method="update", exception=exc)

    @register_service_signal('groupindividual_service.delete')
    def delete(self, obj_data):
        return super().delete(obj_data)

    def _business_data_serializer(self, data):
        def serialize(key, value):
            if key == 'id':
                group_individual = GroupIndividual.objects.get(id=value)
                return f'{group_individual.individual.first_name} {group_individual.individual.last_name}'
            if key == 'group_id':
                group = Group.objects.get(id=value)
                return group.code
            return value

        serialized_data = crud_business_data_builder(data, serialize)
        return serialized_data


class GroupAndGroupIndividualAlignmentService:
    """
        Service used in overridden .save() of GroupIndividual model.
    """

    def __init__(self, user):
        self.user = user

    def handle_head_change(self, group_individual_id, role, group_id):
        """
            Method used for making sure that during head change, the old one is set to default role.
        """
        if role == GroupIndividual.Role.HEAD:
            self._change_head(group_individual_id, group_id)

    def handle_primary_recipient_change(self, group_individual_id, recipient_type, group_id):
        """
            Method used for making sure that during primary recipient change, the old one is set to default role.
        """
        if recipient_type == GroupIndividual.RecipientType.PRIMARY:
            self._change_primary(group_individual_id, group_id)

    def update_json_ext_for_group(self, group):
        """
        This method ensures that json_ext of a group is up-to-date with its roles and members.
        """
        group_individuals = GroupIndividual.objects.filter(group_id=group.id, is_deleted=False)
        head = group_individuals.filter(role=GroupIndividual.Role.HEAD).first()
        primary = group_individuals.filter(recipient_type=GroupIndividual.RecipientType.PRIMARY).first()
        secondary = group_individuals.filter(recipient_type=GroupIndividual.RecipientType.SECONDARY).first()

        group_members = {
            str(individual.individual.id): f"{individual.individual.first_name} {individual.individual.last_name}"
            for individual in group_individuals
        }

        head_str = f'{head.individual.first_name} {head.individual.last_name}' if head else None
        head_id = str(head.individual.id) if head else None
        # The household's data source is its own (set on import), never copied from or cleared by its head
        head_json_ext = {
            k: v for k, v in (head.individual.json_ext if head and head.individual.json_ext else {}).items()
            if k != DATA_SOURCE_FIELD
        }

        primary_str = f'{primary.individual.first_name} {primary.individual.last_name}' if primary else None
        primary_id = str(primary.individual.id) if primary else None

        secondary_str = f'{secondary.individual.first_name} {secondary.individual.last_name}' if secondary else None
        secondary_id = str(secondary.individual.id) if secondary else None

        changes_to_save = {}
        json_ext_minus_keys = {k: v for k, v in group.json_ext.items() if k not in [
            "members", "head", "head_id", "primary_recipient",
            "primary_recipient_id", "secondary_recipient", "secondary_recipient_id", DATA_SOURCE_FIELD,
        ]}

        if json_ext_minus_keys != head_json_ext:
            all_keys = set(head_json_ext.keys()).union(json_ext_minus_keys.keys())
            for key in all_keys:
                value = head_json_ext.get(key)
                if value is None and key in group.json_ext:
                    del group.json_ext[key]
                else:
                    group.json_ext[key] = value

        current_members = group.json_ext.get("members", {})
        additional_members = {k: v for k, v in group_members.items() if k not in current_members}
        remove_members = {k: v for k, v in current_members.items() if k not in group_members}
        updated_members = {**current_members, **additional_members}
        for member_id in remove_members:
            updated_members.pop(member_id, None)

        if current_members != updated_members:
            changes_to_save["members"] = updated_members

        if group.json_ext.get("head") != head_str:
            changes_to_save["head"] = head_str

        if group.json_ext.get("head_id") != head_id:
            changes_to_save["head_id"] = head_id

        if group.json_ext.get("primary_recipient") != primary_str:
            changes_to_save["primary_recipient"] = primary_str

        if group.json_ext.get("primary_recipient_id") != primary_id:
            changes_to_save["primary_recipient_id"] = primary_id

        if group.json_ext.get("secondary_recipient") != secondary_str:
            changes_to_save["secondary_recipient"] = secondary_str

        if group.json_ext.get("secondary_recipient_id") != secondary_id:
            changes_to_save["secondary_recipient_id"] = secondary_id

        if changes_to_save:
            group.json_ext.update(changes_to_save)
            group.save(update_fields=['json_ext'], user=self.user)

    def handle_assure_primary_recipient_in_group(self, group, recipient_type):
        """
            Making sure that group has a head.
        """
        if recipient_type == GroupIndividual.RecipientType.PRIMARY:
            return
        self._assure_primary_recipient_in_group(group)

    def ensure_location_consistent(self, group, individual, role):
        if group.location_id == individual.location_id:
            return

        if role == GroupIndividual.Role.HEAD and group.location_id is None:
            group.location_id = individual.location_id
            group.save(user=self.user)
        else:
            individual.location_id = group.location_id
            individual.save(user=self.user)

    def _assure_primary_recipient_in_group(self, group):
        group_individuals = GroupIndividual.objects.filter(group=group, is_deleted=False)
        primary_exists = group_individuals.filter(recipient_type=GroupIndividual.RecipientType.PRIMARY).exists()
        head_exists = group_individuals.filter(role=GroupIndividual.Role.HEAD).exists()

        if primary_exists:
            return

        new_primary = group_individuals.first()

        if not new_primary:
            return

        new_primary.recipient_type = GroupIndividual.RecipientType.PRIMARY
        if not head_exists:
            new_primary.role = GroupIndividual.Role.HEAD
        new_primary.save(user=self.user)

    def _change_head(self, group_individual_id, group_id):
        heads_queryset = GroupIndividual.objects.filter(group_id=group_id, role=GroupIndividual.Role.HEAD)
        old_head = heads_queryset.exclude(id=group_individual_id).first()

        if not old_head:
            return

        old_head.role = None
        old_head.save(user=self.user)

    def _change_primary(self, group_individual_id, group_id):
        primaries_queryset = GroupIndividual.objects.filter(
            group_id=group_id, recipient_type=GroupIndividual.RecipientType.PRIMARY
        )
        old_primary = primaries_queryset.exclude(id=group_individual_id).first()

        if not old_primary:
            return

        old_primary.recipient_type = None
        old_primary.save(user=self.user)


def _text_columns():
    """Columns read as text: the ones individual_schema declares as strings, so "001" isn't loaded as 1."""
    schema = IndividualConfig.individual_schema or {}
    if isinstance(schema, str):
        try:
            schema = json.loads(schema)
        except ValueError:
            schema = {}
    declared = {
        name for name, field in (schema.get("properties") or {}).items()
        if isinstance(field, dict) and field.get("type") == "string"
    }
    return declared | {"location_code"} | payment_details_text_fields()


def _load_with_text_columns(read, import_file):
    """Loads with pandas' inference, then re-reads the text columns as written: only an empty cell is
    missing there, so codes like "NA" or "NULL" aren't lost. Other columns keep pandas' defaults."""
    dataframe = read(import_file)
    text_fields = payment_details_text_fields()
    text_columns = [
        column for column in dataframe.columns
        if column in _text_columns() or normalize_kyc_header(column) in text_fields
    ]
    if text_columns:
        import_file.seek(0)
        text = read(import_file, usecols=text_columns, dtype=str, keep_default_na=False, na_values=[""])
        dataframe[text_columns] = text[text_columns]
    return dataframe


class IndividualImportService:
    import_loaders = {
        # .csv
        'text/csv': lambda f: _load_with_text_columns(pd.read_csv, f),
        # .xlsx
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet':
            _load_xlsx_with_text_columns,
        # .xls
        'application/vnd.ms-excel': _load_xls_with_text_columns,
        # .ods
        'application/vnd.oasis.opendocument.spreadsheet': _load_ods_with_text_columns,
    }

    def __init__(self, user):
        super().__init__()
        self.user = user

    @register_service_signal('individual.import_individuals')
    def import_individuals(self,
                           import_file: InMemoryUploadedFile,
                           workflow: WorkflowHandler,
                           group_aggregation_column: str):
        upload = self._save_sources(
            import_file,
            normalize_kyc_headers=workflow.name == KYC_DETAILS_WORKFLOW_NAME,
        )
        self._create_individual_data_upload_records(workflow, upload, group_aggregation_column)
        self._trigger_workflow(workflow, upload)
        upload.refresh_from_db()
        if upload.status == IndividualDataSourceUpload.Status.FAIL:
            return {
                'success': False,
                'message': 'The upload workflow failed.',
                'error': upload.error,
                'data': {
                    'upload_uuid': str(upload.uuid),
                    'status': upload.status,
                },
            }
        data = {'upload_uuid': str(upload.uuid)}
        if workflow.name == KYC_DETAILS_WORKFLOW_NAME:
            data['summary'] = self._kyc_upload_summary(upload)
        return {'success': True, 'data': data}

    @staticmethod
    def _kyc_upload_summary(upload):
        """Return immediate KYC metrics; approval is still required to save them."""
        sources = list(
            IndividualDataSource.objects.filter(upload=upload, is_deleted=False).values(
                "json_ext", "validations",
            )
        )
        invalid_sources = [
            source for source in sources
            if (source.get("validations") or {}).get("validation_errors")
        ]

        def has_value(source, field):
            value = (source.get("json_ext") or {}).get(field)
            return bool(_import_text(value))

        return {
            "rows_read": len(sources),
            "records_ready_for_approval": len(sources) - len(invalid_sources),
            "records_rejected": len(invalid_sources),
            "primary_recipients_matched": sum(has_value(source, "ID") for source in sources),
            "primary_recipient_changes":
                IndividualImportService._primary_recipient_changes_from_sources(sources),
            "payment_accounts_submitted": sum(
                has_value(source, "account_number") for source in sources
            ),
            "national_ids_submitted": sum(has_value(source, "nid") for source in sources),
            "errors": len(invalid_sources),
            "status": upload.status,
        }

    @staticmethod
    def _primary_recipient_changes_from_sources(sources):
        changes = []
        seen = set()
        for source in sources:
            validations = source.get("validations") or {}
            for warning in validations.get("validation_warnings") or []:
                details = warning.get("details")
                if warning.get("field_name") != "primary_recipient" or not details:
                    continue
                key = (
                    details.get("form_number"),
                    (details.get("current_recipient") or {}).get("id"),
                    (details.get("proposed_recipient") or {}).get("id"),
                )
                if key not in seen:
                    seen.add(key)
                    changes.append(details)
        return changes

    @transaction.atomic
    def _save_sources(self, import_file, normalize_kyc_headers=False):
        # Method separated as workflow execution must be independent of the atomic transaction.
        upload = self._create_upload_entry(import_file.name)
        dataframe = self._load_import_file(import_file)
        if normalize_kyc_headers:
            dataframe = normalize_kyc_dataframe_headers(dataframe)
        self._validate_dataframe(dataframe)
        self._save_data_source(dataframe, upload)
        return upload

    @transaction.atomic
    def _create_individual_data_upload_records(self, workflow, upload, group_aggregation_column):
        record = IndividualDataUploadRecords(
            data_upload=upload,
            workflow=workflow.name,
            json_ext={"group_aggregation_column": group_aggregation_column}
        )
        record.save(user=self.user)

    def validate_import_individuals(self, upload_id: uuid, individual_sources):
        dataframe = load_dataframe(individual_sources)
        validated_dataframe, invalid_items = self._validate_possible_individuals(
            dataframe,
            upload_id
        )
        return {'success': True, 'data': validated_dataframe, 'summary_invalid_items': invalid_items}

    def validate_payment_details_upload(self, upload_id, accepted=None):
        source_query = IndividualDataSource.objects.filter(
            upload_id=upload_id,
            is_deleted=False,
        )
        if isinstance(accepted, list):
            source_query = source_query.filter(id__in=accepted)
        else:
            source_query = source_query.filter(validations__validation_errors=[])
        sources = list(source_query)
        if not sources:
            return []
        if not any(
            has_payment_details_columns((source.json_ext or {}).keys())
            for source in sources
        ):
            return
        dataframe = load_dataframe(sources)
        validated_dataframe, _ = self._validate_possible_individuals(
            dataframe,
            upload_id,
            persist_scope_errors=False,
        )
        return validated_dataframe

    def synchronize_data_for_reporting(self, upload_id: uuid):
        if 'opensearch_reports' in apps.app_configs:
            from individual.documents import IndividualDocument

            individuals = Individual.objects.filter(individualdatasource__upload=upload_id)
            if not individuals:
                return

            IndividualDocument().update(individuals, 'index')

    def synchronize_kyc_primary_recipients(self, upload_id: uuid, accepted=None):
        """Align approved KYC recipients with the validated primary worker."""
        recipient_ids = []
        sources = IndividualDataSource.objects.filter(upload_id=upload_id, is_deleted=False)
        if isinstance(accepted, list):
            sources = sources.filter(id__in=accepted)
        for source in sources:
            if (source.validations or {}).get("validation_errors"):
                continue
            recipient_id = (source.json_ext or {}).get("ID")
            try:
                recipient_ids.append(uuid.UUID(str(recipient_id)))
            except (TypeError, ValueError, AttributeError):
                continue

        if not recipient_ids:
            return

        memberships = authoritative_primary_worker_memberships().filter(
            individual_id__in=recipient_ids,
        ).select_related("group")
        alignment_service = GroupAndGroupIndividualAlignmentService(self.user)
        for membership in memberships:
            if membership.recipient_type != GroupIndividual.RecipientType.PRIMARY:
                alignment_service.handle_primary_recipient_change(
                    membership.id,
                    GroupIndividual.RecipientType.PRIMARY,
                    membership.group_id,
                )
                membership.recipient_type = GroupIndividual.RecipientType.PRIMARY
                membership.save(user=self.user)
                alignment_service.update_json_ext_for_group(membership.group)

    @staticmethod
    def process_chunk(
        chunk,
        properties,
        unique_validations,
        loc_name_code_district_ids_from_db,
        user_allowed_loc_ids,
        duplicate_village_name_code_tuples,
    ):
        validated_dataframe = []

        for __, row in chunk.iterrows():
            field_validation = {'row': row.to_dict(), 'validations': {}}
            for field, field_properties in properties.items():

                # Validation Calculation
                if "validationCalculation" in field_properties and field in row:
                    field_validation['validations'][field] = IndividualImportService._handle_validation_calculation(row, field, field_properties)

                # Uniqueness Check
                if "uniqueness" in field_properties and field in row:
                    field_validation['validations'][f'{field}_uniqueness'] = IndividualImportService._handle_uniqueness(row, field, unique_validations)

            if 'location_name' in chunk.columns:
                field_validation['validations']['location_name'] = (
                    IndividualImportService._validate_location(
                        row.location_name,
                        row.location_code,
                        loc_name_code_district_ids_from_db,
                        user_allowed_loc_ids,
                        duplicate_village_name_code_tuples,
                    )
                )

            validated_dataframe.append(field_validation)

        return validated_dataframe

    def _validate_possible_individuals(
        self,
        dataframe: DataFrame,
        upload_id: uuid,
        persist_scope_errors=True,
    ):
        schema_dict = json.loads(IndividualConfig.individual_schema)
        properties = schema_dict.get("properties", {})

        unique_fields = [
            field for field, props in properties.items()
            if "uniqueness" in props and field in dataframe.columns
        ]
        unique_validations = {}
        if unique_fields:
            unique_validations = {
                field: dataframe[field].duplicated(keep=False)
                for field in unique_fields
            }

        check_location = 'location_name' in dataframe.columns
        if check_location:
            # Issue a single DB query instead of per row for efficiency
            loc_name_code_district_ids_from_db = self._query_location_district_ids(dataframe)
            user_allowed_loc_ids = LocationManager().get_allowed_ids(self.user)
            duplicate_village_name_code_tuples = self._query_duplicate_village_name_code()
        else:
            loc_name_code_district_ids_from_db = None
            user_allowed_loc_ids = None
            duplicate_village_name_code_tuples = None

        # TODO: Use ProcessPoolExecutor after resolving django dependency loading issue
        validated_dataframe = IndividualImportService.process_chunk(
            dataframe,
            properties,
            unique_validations,
            loc_name_code_district_ids_from_db,
            user_allowed_loc_ids,
            duplicate_village_name_code_tuples,
        )

        self._validate_payment_details_rows(
            dataframe,
            validated_dataframe,
            detect_scope_errors=not persist_scope_errors,
        )
        self.save_validation_error_in_data_source_bulk(
            validated_dataframe,
            persist_scope_errors=persist_scope_errors,
        )
        invalid_items = fetch_summary_of_broken_items(upload_id)
        return validated_dataframe, invalid_items

    def _validate_payment_details_rows(
        self,
        dataframe,
        validated_dataframe,
        detect_scope_errors=False,
    ):
        if not has_payment_details_columns(dataframe.columns):
            return

        payment_fields = sorted(payment_details_fields())
        all_payment_fields = sorted(all_payment_details_fields())
        rows_by_form_number = {}
        raw_form_numbers = set()
        for field_validation in validated_dataframe:
            row = field_validation["row"]
            if not any(_has_import_value(row.get(field)) for field in all_payment_fields):
                continue
            form_number = _import_text(row.get("form_number"))
            if form_number:
                normalized_form_number = _normalize_import_text(form_number)
                rows_by_form_number.setdefault(normalized_form_number, []).append(field_validation)
                raw_form_numbers.add(form_number)

        matches_by_form_number = self._find_payment_details_recipients(raw_form_numbers)
        scope_error_form_numbers = set()
        if detect_scope_errors:
            unmatched_form_numbers = {
                form_number
                for form_number in rows_by_form_number
                if (
                    len(matches_by_form_number.get(form_number, [])) != 1
                    or matches_by_form_number[form_number][0][1] is None
                )
            }
            if unmatched_form_numbers:
                unscoped_matches = self._find_payment_details_recipients(
                    raw_form_numbers,
                    enforce_user_scope=False,
                )
                scope_error_form_numbers = {
                    form_number
                    for form_number, matches in unscoped_matches.items()
                    if form_number in unmatched_form_numbers
                    and len(matches) == 1
                    and matches[0][1] is not None
                }
        matched_groups = {
            group.id: group
            for matches in matches_by_form_number.values()
            for group, recipient in matches
            if group is not None and recipient is not None
        }
        current_primary_by_group = {
            membership.group_id: membership
            for membership in GroupIndividual.objects.filter(
                group_id__in=matched_groups,
                recipient_type=GroupIndividual.RecipientType.PRIMARY,
                is_deleted=False,
                individual__is_deleted=False,
            ).select_related("individual")
        }
        source_ids = [
            field_validation["row"].get("id")
            for field_validation in validated_dataframe
            if field_validation["row"].get("id")
        ]
        sources_by_id = {
            str(source.id): source
            for source in IndividualDataSource.objects.filter(
                id__in=source_ids,
                is_deleted=False,
            )
        }

        for field_validation in validated_dataframe:
            row = field_validation["row"]
            if not any(_has_import_value(row.get(field)) for field in all_payment_fields):
                continue

            validations = field_validation["validations"]

            def reject(field, message):
                validations[f"payment_details_{field}"] = {
                    "field_name": field,
                    "success": False,
                    "note": message,
                }

            form_number = _import_text(row.get("form_number"))
            nid = _import_text(row.get("nid") or row.get("national_id"))
            account_number = row.get("account_number")

            for field, value in (
                ("form_number", form_number),
                ("nid", nid),
                ("first_name", _import_text(row.get("first_name"))),
                ("last_name", _import_text(row.get("last_name"))),
            ):
                if not value:
                    reject(field, f"{field} is required for payment details.")
            for field in payment_fields:
                if not _has_import_value(row.get(field)):
                    reject(field, f"{field} is required for payment details.")

            if "account_number" in payment_fields and account_number is not None and not pd.isna(account_number):
                if not isinstance(account_number, str):
                    reject("account_number", "account_number must be provided as text.")
                elif (
                    account_number == INVALID_NUMERIC_EXCEL_CELL
                    or SCIENTIFIC_NOTATION.fullmatch(account_number.strip())
                    or DECIMAL_ACCOUNT_NUMBER.fullmatch(account_number.strip())
                    or any(character.isspace() for character in account_number)
                ):
                    reject(
                        "account_number",
                        "account_number must be text without scientific notation, decimals, or spaces.",
                    )
            provider_code = row.get("payment_provider_code")
            if _has_import_value(provider_code) and not isinstance(provider_code, str):
                reject("payment_provider_code", "payment_provider_code must be provided as text.")

            if not form_number:
                continue

            normalized_form_number = _normalize_import_text(form_number)
            duplicate_rows = rows_by_form_number.get(normalized_form_number, [])
            if len(duplicate_rows) > 1:
                submitted_details = {
                    tuple(
                        _normalize_import_text(item["row"].get(field))
                        for field in ["nid", *all_payment_fields]
                    )
                    for item in duplicate_rows
                }
                if len(submitted_details) > 1:
                    reject(
                        "form_number",
                        "Conflicting payment details were submitted for this form_number.",
                    )

            recipient_matches = matches_by_form_number.get(normalized_form_number, [])
            if len(recipient_matches) != 1 or recipient_matches[0][1] is None:
                reject(
                    "form_number",
                    "The form_number does not identify exactly one household with a current primary recipient "
                    "in your permitted district.",
                )
                if normalized_form_number in scope_error_form_numbers:
                    field_validation["scope_error"] = True
                continue

            group, recipient = recipient_matches[0]
            from household_validation.identity import get_household_form_number
            if _normalize_import_text(get_household_form_number(group, recipient)) != normalized_form_number:
                reject("form_number", "The form_number does not match the household.")
                continue

            # KYC is an authoritative update of the recipient's identity and
            # payment details.  The submitted National ID may therefore fill
            # a blank value or replace an existing one after approval.

            for field in ("first_name", "last_name"):
                submitted_name = _normalize_import_text(row.get(field))
                current_name = _normalize_import_text(getattr(recipient, field))
                if submitted_name and current_name and submitted_name != current_name:
                    validations[f"payment_details_{field}_warning"] = {
                        "field_name": field,
                        "success": True,
                        "warning": True,
                        "note": f"The submitted {field.replace('_', ' ')} differs from the current primary recipient.",
                    }

            submitted_id = _import_text(row.get("ID"))
            if submitted_id and submitted_id.casefold() != str(recipient.id).casefold():
                reject("ID", "The supplied Individual ID does not match the primary recipient for this form_number.")

            current_primary = current_primary_by_group.get(group.id)
            current_individual = current_primary.individual if current_primary else None
            if current_individual is None or current_individual.id != recipient.id:
                has_errors = any(
                    not value.get("success", False) and not value.get("warning")
                    for value in validations.values()
                )
                if not has_errors:
                    old_recipient = (
                        _recipient_identity_summary(current_individual)
                        if current_individual else None
                    )
                    new_recipient = _recipient_identity_summary(
                        recipient,
                        national_id=nid,
                    )
                    old_name = old_recipient["name"] if old_recipient else "No current primary recipient"
                    validations["primary_recipient_change"] = {
                        "field_name": "primary_recipient",
                        "success": True,
                        "warning": True,
                        "note": (
                            "Approval will change the primary recipient from "
                            f"{old_name} to {new_recipient['name']}."
                        ),
                        "details": {
                            "form_number": form_number,
                            "current_recipient": old_recipient,
                            "proposed_recipient": new_recipient,
                        },
                    }

            row["ID"] = str(recipient.id)
            source_id = row.get("id")
            if source_id:
                source = sources_by_id.get(str(source_id))
                if source:
                    linkage = {
                        "ID": str(recipient.id),
                    }
                    linkage.update({
                        key: _import_text(row.get(key))
                        for key in ("household_id", "validation_batch_id", "validation_row_id")
                        if key in row
                    })
                    if any((source.json_ext or {}).get(key) != value for key, value in linkage.items()):
                        source.json_ext = {**(source.json_ext or {}), **linkage}
                        source.save(user=self.user)

    def _find_payment_details_recipients(
        self,
        requested_form_numbers,
        enforce_user_scope=True,
    ):
        if not requested_form_numbers:
            return {}

        from django.db.models import Q

        requested_form_numbers = list(requested_form_numbers)
        # JSONB equality is type-aware. UBR data contains form numbers stored
        # both as JSON strings and JSON numbers, while spreadsheet uploads
        # always provide text. Query both representations so e.g. "30201307"
        # also matches 30201307, without converting identifiers with leading
        # zeroes or non-numeric characters.
        form_number_lookup_values = set(requested_form_numbers)
        form_number_lookup_values.update(
            int(value)
            for value in requested_form_numbers
            if str(value).isdigit() and not str(value).startswith("0")
        )
        primary_memberships = authoritative_primary_worker_memberships().select_related("individual")
        groups = Group.objects.filter(is_deleted=False).filter(
            Q(json_ext__form_number__in=form_number_lookup_values)
            | (
                primary_worker_membership_filter("groupindividuals")
                & Q(groupindividuals__individual__json_ext__form_number__in=form_number_lookup_values)
            )
        ).prefetch_related(
            Prefetch(
                "groupindividuals",
                queryset=primary_memberships,
                to_attr="payment_details_primary_memberships",
            )
        ).distinct()
        if enforce_user_scope:
            groups = Group.get_queryset(groups, self.user)

        matches = {}
        for group in groups:
            primary_members = [
                membership
                for membership in group.payment_details_primary_memberships
                if not membership.individual.is_deleted
            ]
            group_form_number = (group.json_ext or {}).get("form_number")
            candidate_form_numbers = {str(group_form_number)} if group_form_number else set()
            candidate_form_numbers.update(
                str((membership.individual.json_ext or {}).get("form_number"))
                for membership in primary_members
                if (membership.individual.json_ext or {}).get("form_number")
            )
            matching_form_numbers = {
                form_number
                for form_number in candidate_form_numbers
                if _normalize_import_text(form_number)
                in {_normalize_import_text(value) for value in requested_form_numbers}
            }
            for form_number in matching_form_numbers:
                key = _normalize_import_text(form_number)
                recipient = primary_members[0].individual if len(primary_members) == 1 else None
                matches.setdefault(key, []).append((group, recipient))
        return matches

    @staticmethod
    def _query_location_district_ids(df):
        unique_tuples = df[['location_name', 'location_code']].drop_duplicates()
        query = Q()
        for __, row in unique_tuples.iterrows():
            query |= Q(name=row['location_name'], code=row['location_code'])
        locations = Location.objects.filter(type="V", *Location.filter_validity()).filter(query)
        return {(loc.name, loc.code): loc.parent.parent.id for loc in locations}

    @staticmethod
    def _query_duplicate_village_name_code():
        return (
            Location.objects
            .filter(type="V", *Location.filter_validity())
            .values('name', 'code')
            .annotate(name_count=Count('id'))
            .filter(name_count__gt=1)
            .values_list('name', 'code')
        )

    @staticmethod
    def _validate_location(
        location_name,
        location_code,
        loc_name_code_district_ids_from_db,
        user_allowed_loc_ids,
        duplicate_village_name_code_tuples
    ):
        result = {
            'field_name': 'location_name',
        }
        if (pd.isna(location_name) or location_name == "") and (pd.isna(location_code) or location_code == ""):
            result['success'] = True
        elif loc_name_code_district_ids_from_db is None and user_allowed_loc_ids is None:
            result['success'] = True
        elif (location_name, location_code) not in loc_name_code_district_ids_from_db:
            result['success'] = False
            result['note'] = f"Location with name '{location_name}' and code '{location_code}' is not valid. Please check the spelling against the list of locations in the system."
        elif (location_name, location_code) in duplicate_village_name_code_tuples:
            result['success'] = False
            result['note'] = f"Location with name '{location_name}' and code '{location_code}' is ambiguous, because there are more than one location with this name and code found in the system."
        elif loc_name_code_district_ids_from_db[(location_name, location_code)] not in user_allowed_loc_ids:
            result['success'] = False
            result['note'] = f"Location with name '{location_name}' and code '{location_code}' is outside the current user's location permissions."
        else:
            result['success'] = True
        return result

    @staticmethod
    def _handle_uniqueness(row, field, unique_validations):
        success = not unique_validations[field].loc[row.name]
        result = {
            "success": success,
            "field_name": field,
        }
        if not success:
            result["note"] = f"'{field}' Field value '{row[field]}' is duplicated"
        return result

    @staticmethod
    def _handle_validation_calculation(row, field, field_properties):
        validation_calculation = field_properties.get("validationCalculation", {}).get("name")
        if not validation_calculation:
            raise ValueError("Missing validation name")
        calculation_uuid = IndividualConfig.validation_calculation_uuid
        calculation = get_calculation_object(calculation_uuid)
        result_row = calculation.calculate_if_active_for_object(
            validation_calculation,
            calculation_uuid,
            field_name=field,
            field_value=row[field],
        )
        return result_row

    def _create_upload_entry(self, filename):
        upload = IndividualDataSourceUpload(source_name=filename, source_type='individual import')
        upload.save(username=self.user.login_name)
        return upload

    def _validate_dataframe(self, dataframe: pd.DataFrame):
        if dataframe is None:
            raise ValueError("Unknown error while loading import file")
        if dataframe.empty:
            raise ValueError("Import file is empty")

    def _load_import_file(self, import_file) -> pd.DataFrame:
        if import_file.content_type not in self.import_loaders:
            raise ValueError("Unsupported content type: {}".format(import_file.content_type))

        return self.import_loaders[import_file.content_type](import_file)

    def _save_data_source(self, dataframe: pd.DataFrame, upload: IndividualDataSourceUpload):
        data_source_objects = []

        for __, row in dataframe.iterrows():
            ds = IndividualDataSource(
                upload=upload,
                json_ext=json.loads(row.to_json()),
                validations={},
                user_created=self.user,
                user_updated=self.user,
                uuid=uuid.uuid4()
            )
            data_source_objects.append(ds)

        IndividualDataSource.objects.bulk_create(data_source_objects)

    def _trigger_workflow(self,
                          workflow: WorkflowHandler,
                          upload: IndividualDataSourceUpload):
        try:
            # Before the run in order to avoid racing conditions
            upload.status = IndividualDataSourceUpload.Status.TRIGGERED
            upload.save(username=self.user.login_name)

            result = workflow.run({
                # Core user UUID required
                'user_uuid': str(User.objects.get(username=self.user.login_name).id),
                'upload_uuid': str(upload.uuid),
            })

            # Conditions are safety measure for workflows. Usually handles like PythonHandler or LightningHandler
            #  should follow this pattern but return type is not determined in workflow.run abstract.
            if result and isinstance(result, dict) and result.get('success') is False:
                raise ValueError(result.get('message', 'Unexpected error during the workflow execution'))
        except ValueError as e:
            upload.status = IndividualDataSourceUpload.Status.FAIL
            upload.error = {'workflow': str(e)}
            upload.save(username=self.user.login_name)
            return upload

    def save_validation_error_in_data_source_bulk(
        self,
        validated_dataframe,
        persist_scope_errors=True,
    ):
        data_sources_to_update = []

        for field_validation in validated_dataframe:
            row = field_validation['row']
            error_fields = []
            warning_fields = []

            for key, value in field_validation['validations'].items():
                if (
                    not persist_scope_errors
                    and field_validation.get("scope_error")
                    and key == "payment_details_form_number"
                    and "permitted district" in (value.get("note") or "")
                ):
                    continue
                result = {
                    "field_name": value.get('field_name'),
                    "note": value.get('note'),
                }
                if value.get("details"):
                    result["details"] = value["details"]
                if value.get("warning"):
                    warning_fields.append(result)
                elif not value.get('success', False):
                    error_fields.append(result)

            data_sources_to_update.append(
                IndividualDataSource(
                    id=row['id'],
                    validations={
                        'validation_errors': error_fields,
                        'validation_warnings': warning_fields,
                    }
                )
            )

        if data_sources_to_update:
            IndividualDataSource.objects.bulk_update(data_sources_to_update, ['validations'])

    def create_task_with_importing_valid_items(self, upload_id: uuid):
        if IndividualConfig.enable_maker_checker_for_individual_upload:
            IndividualTaskCreatorService(self.user) \
                .create_task_with_importing_valid_items(upload_id)
        else:
            record = IndividualDataUploadRecords.objects.get(
                data_upload_id=upload_id,
                is_deleted=False
            )
            from individual.signals.on_validation_import_valid_items import IndividualItemsImportTaskCompletionEvent
            IndividualItemsImportTaskCompletionEvent(
                IndividualConfig.validation_import_valid_items_workflow,
                record,
                record.data_upload.id,
                self.user
            ).run_workflow()

    def create_task_with_update_valid_items(self, upload_id: uuid, force_maker_checker=False):
        # Resolve automatically if maker-checker not enabled
        if force_maker_checker or IndividualConfig.enable_maker_checker_for_individual_update:
            IndividualTaskCreatorService(self.user) \
                .create_task_with_update_valid_items(upload_id)
        else:
            record = IndividualDataUploadRecords.objects.get(
                data_upload_id=upload_id,
                is_deleted=False
            )
            from individual.signals.on_validation_import_valid_items import IndividualItemsUploadTaskCompletionEvent
            IndividualItemsUploadTaskCompletionEvent(
                IndividualConfig.validation_upload_valid_items_workflow,
                record,
                record.data_upload.id,
                self.user
            ).run_workflow()


class IndividualTaskCreatorService:

    def __init__(self, user):
        self.user = user

    def create_task_with_importing_valid_items(self, upload_id: uuid):
        self._create_task(upload_id, IndividualConfig.validation_import_valid_items)

    def create_task_with_update_valid_items(self, upload_id: uuid):
        self._create_task(upload_id, IndividualConfig.validation_upload_valid_items)

    @register_service_signal('individual.update_task')
    @transaction.atomic()
    def _create_task(self, upload_id, business_event):
        from tasks_management.services import TaskService
        from tasks_management.apps import TasksManagementConfig
        upload_record = IndividualDataUploadRecords.objects.get(
            data_upload_id=upload_id,
            is_deleted=False
        )
        json_ext = {
            'source_name': upload_record.data_upload.source_name,
            'workflow': upload_record.workflow,
            'percentage_of_invalid_items': self.__calculate_percentage_of_invalid_items(upload_id),
            'data_upload_id': str(upload_id),
            'group_aggregation_column':
                upload_record.json_ext.get('group_aggregation_column')
                if isinstance(upload_record.json_ext, dict)
                else None,
        }
        if upload_record.workflow == KYC_DETAILS_WORKFLOW_NAME:
            validations = IndividualDataSource.objects.filter(
                upload_id=upload_id,
                is_deleted=False,
            ).values("validations")
            json_ext["primary_recipient_changes"] = (
                IndividualImportService._primary_recipient_changes_from_sources(validations)
            )
        TaskService(self.user, trusted_internal=True).create({
            'source': 'import_valid_items',
            'entity': upload_record,
            'status': Task.Status.RECEIVED,
            'benefit_plan_is_shared': True,
            'executor_action_event': TasksManagementConfig.default_executor_event,
            'business_event': business_event,
            'json_ext': json_ext
        })

        data_upload = upload_record.data_upload
        data_upload.status = IndividualDataSourceUpload.Status.WAITING_FOR_VERIFICATION
        data_upload.save(user=self.user)

    def __calculate_percentage_of_invalid_items(self, upload_id):
        number_of_valid_items = len(fetch_summary_of_valid_items(upload_id))
        number_of_invalid_items = len(fetch_summary_of_broken_items(upload_id))
        total_items = number_of_invalid_items + number_of_valid_items

        if total_items == 0:
            percentage_of_invalid_items = 0
        else:
            percentage_of_invalid_items = (number_of_invalid_items / total_items) * 100

        percentage_of_invalid_items = round(percentage_of_invalid_items, 2)
        return percentage_of_invalid_items
