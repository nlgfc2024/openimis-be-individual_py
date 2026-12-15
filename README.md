# openIMIS Backend individual reference module
This repository holds the files of the openIMIS Backend Individual reference module.
It is dedicated to be deployed as a module of [openimis-be_py](https://github.com/openimis/openimis-be_py).

## ORM mapping:
* individual_individual, individual_historicalindividual > Individual
* individual_individualdatasource, individual_historicalindividualdatasource > IndividualDataSource
* individual_individualdatasourceupload, individual_historicalindividualdatasourceupload > IndividualDataSourceUpload
* individual_group, individual_historicalgroup > Group
* individual_groupindividual, individual_historicalgroupindividual > GroupIndividual

## GraphQl Queries
* individual
* individualDataSource
* individualDataSourceUpload
* group
* groupIndividual
* groupExport
* individualExport
* groupIndividualExport

## Benefit Plan Access Control — Shared Registry Behaviour

Individuals and households remain part of a shared registry regardless of the
user's assigned programme. Benefit Plan access controls programme-specific
beneficiaries and related information, not the general registry.

- General Individual and Household records remain shared. Existing role and
  location permissions continue to apply.
- `individual`, `group`, `groupIndividual`, and their general registry history
  queries remain accessible under their existing permissions and do not
  require `benefitPlanId`.
- A query that explicitly supplies `benefitPlanId` must validate the user's
  access to that programme.
- Programme-specific beneficiary, KYC, and upload information remains
  protected by Benefit Plan access control.
- General-registry uploads are shared only when they are explicitly identified
  by an Individual upload record and have no Benefit Plan association. Missing
  ownership metadata is not treated as proof that an upload is general.
- When Social Protection is not installed, or Benefit Plan enforcement is
  disabled, the Individual module retains its legacy behaviour.

The Individual and Household registries must not be globally isolated by
Benefit Plan.

## GraphQL Mutations - each mutation emits default signals and return standard error lists (cfr. openimis-be-core_py)
* createIndividual
* updateIndividual
* deleteIndividual
* createGroup
* updateGroup
* deleteGroup
* addIndividualToGroup
* editIndividualInGroup
* removeIndividualFromGroup
* createGroupIndividuals

## Services
- Individual
  - create
  - update
  - delete
- IndividualDataSource
  - create
  - update
  - delete
- Group
  - create
  - update
  - delete
  - create_group_individuals
  - update_group_individuals
- GroupIndividualService
  - create
  - update
  - delete

## Configuration options (can be changed via core.ModuleConfiguration)
* gql_individual_search_perms: required rights to call individual GraphQL Query (default: ["159001"])
* gql_individual_create_perms: required rights to call createIndividual GraphQL Mutation (default: ["159002"])
* gql_individual_update_perms: required rights to call updateIndividual GraphQL Mutation (default: ["159003"])
* gql_individual_delete_perms: required rights to call deleteIndividual GraphQL Mutation (default: ["159004"])
* gql_kyc_payment_details_perms: required rights to query Individual paymentDetails and view sensitive KYC audit changes (default: ["159006"])
* gql_group_search_perms: required rights to call group GraphQL Mutation (default: ["180001"])
* gql_group_create_perms: required rights to call createGroup and addIndividualToGroup and createGroupIndividuals GraphQL Mutation (default: ["180002"])
* gql_group_update_perms: required rights to call updateGroup and editIndividualInGroup GraphQL Mutation (default: ["180003"])
* gql_group_delete_perms: required rights to call deleteGroup and removeIndividualFromGroup GraphQL Mutation (default: ["180004"])


## Individual reports dashboard
`import_data/individual_overview_dashboard.ndjson` is the dashboard of the Individual reports page: registered
individuals by gender, age, marital status, disability, fitness for work, wealth quintile and PMT score, with
District, TA, GVH and Village filters. It reads the `individual` index, whose `location` holds each individual's
district, TA, GVH and village. Recreate the index first, so the PMT score is mapped as a number and the location as
keywords, then fill it:

```
python manage.py opensearch index rebuild individual --force
python manage.py opensearch document index -i individual --force -p
```

Import the file in OpenSearch Dashboards (Saved objects → Import), then set the URL of the `Individual` dashboard
under Dashboards → Manage Dashboards:

```
app/dashboards#/view/0af560a7-d89c-5b55-8868-7937a9c7cb85?embed=true&hide-filter-bar=true
```

The file is generated: change `import_data/individual_overview_dashboard.py` and run it to rewrite the file
(`--import` also uploads it to `--osd-url`). `import_data/dashboard_builder.py` holds the helpers it uses.

## openIMIS Modules Dependencies
- core

## Enabling Python Workflows
Module comes with simple workflows for individual data upload. 
They should be used for the development purposes, not in production environment. 
To activate these Python workflows, a configuration change is required. 
Specifically, the `enable_python_workflows` parameter to `true` within module config.

Workflows:
 * individual upload
 * individual update
 * KYC details update (uses the individual update validation and approval flow;
   accepts form_number, nid, first_name, last_name, account_number,
   account_name, bank, optional payment_provider_code, and optional
   location/context columns; the upload dialog's Template button provides the
   configured CSV template)

The KYC columns and accepted header aliases can be customized in the backend
`individual` module configuration under `kyc_payment_details`. Unspecified
values retain their defaults:

```json
{
  "kyc_payment_details": {
    "payment_fields": ["account_number", "account_name", "bank"],
    "optional_payment_fields": ["payment_provider_code"],
    "location_columns": ["district", "ta", "gvh", "village"],
    "context_columns": ["catchment", "gender", "phase_name"],
    "template_columns": [
      "form_number", "district", "ta", "gvh", "village", "catchment",
      "first_name", "last_name", "nid", "account_number", "account_name", "bank",
      "payment_provider_code"
    ],
    "header_aliases": {
      "wallet account number": "account_number",
      "payment provider": "bank",
      "provider code": "payment_provider_code"
    }
  }
}
```

Supported stored payment keys are `account_number`, `account_name`, `bank`, and
`payment_provider_code`. By default, the first three are required and
`payment_provider_code` is optional. Configure alternate incoming headings
through `header_aliases`, mapping each heading to its corresponding stored key.
Payment details can only be created or changed through the approved KYC
workflow; generic Individual edits and imports cannot change them.

The `paymentDetails` GraphQL field, including KYC upload-task previews, is
permission-gated by `gql_kyc_payment_details_perms`. The same right controls
National ID and payment-detail old/new values in Individual and household
change logs. General `jsonExt` responses and generic exports omit payment
details. Explicit account columns in a phase-scoped, primary-recipient group
export also require this right. The migration grants right `159006` only to the
IMIS administrator role when that role exists. Explicitly grant the right to
every other role that needs to view payment details or sensitive KYC audit
values, including KYC review and approval roles. KYC changes approved after
this history capture is deployed record old and new snapshots; earlier raw-SQL
KYC updates do not have recoverable field-level history.


## Additional Field Definition

Individual model comes with a minimal set of fields: `first_name`, `last_name`, `dob`.
To add additional fields, define them in the backend admin interface by adding a Module configuration for `individual`:

1. In the web app, visit URL path `/api/admin/core/moduleconfiguration` in browser
2. Click on ADD MODULE CONFIGURATION
3. Fill in the form with the following values:
    - Module: individual
    - Layer: backend
    - Version: 1
    - Config: `{"individual_schema": "{\"$id\": \"https://example.com/beneficiares.schema.json\", \"type\": \"object\", \"title\": \"Record of beneficiares\", \"$schema\": \"http://json-schema.org/draft-04/schema#\", \"properties\": {\"email\": {\"type\": \"string\", \"description\": \"email address to contact with beneficiary\", \"validationCalculation\": {\"name\": \"EmailValidationStrategy\"}}, \"able_bodied\": {\"type\": \"boolean\", \"description\": \"Flag determining whether someone is able bodied or not\"}, \"national_id\": {\"type\": \"string\", \"description\": \"national id\"}, \"educated_level\": {\"type\": \"string\", \"description\": \"The level of person when it comes to the school/education/studies\"}, \"chronic_illness\": {\"type\": \"boolean\", \"description\": \"Flag determining whether someone has such kind of illness or not\"}, \"national_id_type\": {\"type\": \"string\", \"description\": \"A type of national id\"}, \"number_of_elderly\": {\"type\": \"integer\", \"description\": \"Number of elderly\"}, \"number_of_children\": {\"type\": \"integer\", \"description\": \"Number of children\"}, \"beneficiary_data_source\": {\"type\": \"string\", \"description\": \"The source from where such beneficiary comes\"}}, \"description\": \"This document records the details beneficiares\"}"}`
   Modify the `Config` value accordingly with your individual additional field definitions.
4. Click on SAVE

### Generate dummy individuals for development

**Requirements**

- [openimis-be_py](https://github.com/openimis/openimis-be_py) repo is cloned and setup locally. Django command execution requires this repo.
- Ensure all dependencies are installed, see openimis-be_py [README](https://github.com/openimis/openimis-be_py/blob/develop/README.md#developers-setup)

First, generate a csv file with a list of individuals which can be used for uploading:

```bash
# go to the openimis-be_py repo, openIMIS folder
cd ../openimis-be_py/openIMIS/

python manage.py fake_individuals
```

The `fake_individuals` command generates 100 individuals using the sample `individual_schema` provided above.
Feel free to modify the fields and number of individuals as needed.
The last line of the output should provide the path to the temporary csv file that contains the list of dummy individuals.

Then upload the generated csv file in the web app:
- Go to "Social Protection" > "Individuals" > "UPLOAD" and select the generated csv as the file to upload.
- Choose "Python Import Individuals" as the Workflow, leave "Create groups from column:" empty, then click on UPLOAD INDIVIDUALS.
- Go to "Task Management" > "All Tasks", find and approve the `import_valid_items` task.
- Then you should see the list of individuals appear under "Social Protection" > "Individuals"
