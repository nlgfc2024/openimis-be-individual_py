from django.apps import apps
from django.conf import settings

is_unit_test_env = getattr(settings, 'IS_UNIT_TEST_ENV', False)

# Check if the 'opensearch_reports' app is in INSTALLED_APPS
if 'opensearch_reports' in apps.app_configs:
    from opensearch_reports.service import BaseSyncDocument
    from django_opensearch_dsl import fields as opensearch_fields
    from django_opensearch_dsl.registries import registry
    from individual.models import (
        Individual,
        IndividualDataSourceUpload,
        GroupIndividual,
        Group
    )
    from individual.reporting import location_levels

    # skip indexing on model update when running unit tests to avoid connection issues
    auto_refresh = not is_unit_test_env

    @registry.register_document
    class IndividualDocument(BaseSyncDocument):
        DASHBOARD_NAME = 'Individual'

        first_name = opensearch_fields.KeywordField()
        last_name = opensearch_fields.KeywordField()
        dob = opensearch_fields.DateField()
        date_created = opensearch_fields.DateField()
        # Imports store the PMT score as text; mapped as a number so the dashboards can average it
        json_ext = opensearch_fields.ObjectField(properties={'household_pmt_score': opensearch_fields.FloatField()})
        location = opensearch_fields.ObjectField(properties={
            level: opensearch_fields.ObjectField(properties={
                'code': opensearch_fields.KeywordField(), 'name': opensearch_fields.KeywordField()})
            for level in ('district', 'ta', 'gvh', 'village')
        })

        class Index:
            name = 'individual'
            settings = {
                'number_of_shards': 1,
                'number_of_replicas': 0
            }
            auto_refresh = auto_refresh

        class Django:
            model = Individual
            fields = [
                'id'
            ]
            queryset_pagination = 5000

        def get_queryset(self, *args, **kwargs):
            return super().get_queryset(*args, **kwargs).select_related('location__parent__parent__parent')

        def prepare_location(self, instance):
            return location_levels(instance.location)

        def prepare_json_ext(self, instance):
            json_ext_data = instance.json_ext
            json_data = self.__flatten_dict(json_ext_data)
            return json_data

        def __flatten_dict(self, d, parent_key='', sep='__'):
            items = {}
            for k, v in d.items():
                new_key = f"{parent_key}{sep}{k}" if parent_key else k
                if isinstance(v, dict):
                    items.update(self.__flatten_dict(v, new_key, sep=sep))
                else:
                    items[new_key] = v
            return items

    @registry.register_document
    class GroupIndividualDocument(BaseSyncDocument):
        DASHBOARD_NAME = 'Group'

        group = opensearch_fields.ObjectField(properties={
            'id': opensearch_fields.KeywordField(),
            'code': opensearch_fields.KeywordField(),
            'json_ext': opensearch_fields.ObjectField(),
        })
        individual = opensearch_fields.ObjectField(properties={
            'first_name': opensearch_fields.KeywordField(),
            'last_name': opensearch_fields.KeywordField(),
            'dob': opensearch_fields.DateField(),
        })
        role = opensearch_fields.KeywordField()
        recipient_type = opensearch_fields.KeywordField(),
        json_ext = opensearch_fields.ObjectField()

        class Index:
            name = 'group_individual'
            settings = {
                'number_of_shards': 1,
                'number_of_replicas': 0
            }
            auto_refresh = auto_refresh

        class Django:
            model = GroupIndividual
            related_models = [Group, Individual]
            fields = [
                'id'
            ]
            queryset_pagination = 5000

        def get_instances_from_related(self, related_instance):
            if isinstance(related_instance, Group):
                return GroupIndividual.objects.filter(
                    group=related_instance
                )
            elif isinstance(related_instance, Individual):
                return GroupIndividual.objects.filter(individual=related_instance)

        def prepare_group(self, instance):
            group = instance.group
            json_ext = {k: v for k, v in (group.json_ext or {}).items() if k != 'members'}
            return {'id': str(group.id), 'code': group.code, 'json_ext': json_ext}

        def prepare_json_ext(self, instance):
            json_ext_data = instance.json_ext
            json_data = self.__flatten_dict(json_ext_data)
            return json_data

        def __flatten_dict(self, d, parent_key='', sep='__'):
            items = {}
            for k, v in d.items():
                new_key = f"{parent_key}{sep}{k}" if parent_key else k
                if isinstance(v, dict):
                    items.update(self.__flatten_dict(v, new_key, sep=sep))
                else:
                    items[new_key] = v
            return items

    @registry.register_document
    class IndividualDataSourceDocument(BaseSyncDocument):
        DASHBOARD_NAME = 'DataUpdates'

        source_name = opensearch_fields.KeywordField()
        source_type = opensearch_fields.KeywordField()
        date_created = opensearch_fields.DateField()
        status = opensearch_fields.KeywordField()
        error = opensearch_fields.ObjectField()

        class Index:
            name = 'individual_data_source_upload'
            settings = {
                'number_of_shards': 1,
                'number_of_replicas': 0
            }
            auto_refresh = auto_refresh

        class Django:
            model = IndividualDataSourceUpload
            fields = [
                'id'
            ]
            queryset_pagination = 5000
