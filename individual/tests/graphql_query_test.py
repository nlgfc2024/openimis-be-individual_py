import json
from types import SimpleNamespace
from unittest.mock import patch

from individual.tests.test_helpers import (
    create_individual,
    create_group,
    create_group_with_individual,
    IndividualGQLTestCase,
)
from individual.schema import Query
from individual.models import GroupIndividual
from location.test_helpers import create_test_village


class IndividualGQLQueryTest(IndividualGQLTestCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        cls.individual_a, cls.group_a, cls.group_individual_a = create_group_with_individual(
            cls.admin_user.username,
            group_override={'location': cls.village_a},
            individual_override={'location': cls.village_a},
        )

        cls.individual_a_no_group = create_individual(
            cls.admin_user.username,
            payload_override={'location': cls.village_a},
        )

        cls.individual_no_loc, cls.group_no_loc, _ = create_group_with_individual(
            cls.admin_user.username,
        )

        cls.individual_no_loc_no_group = create_individual(cls.admin_user.username)

        cls.individual_b, cls.group_b, _ = create_group_with_individual(
            cls.admin_user.username,
            group_override={'location': cls.village_b},
            individual_override={'location': cls.village_b},
        )

    def test_group_query_optimizes_list_but_not_export(self):
        list_info = SimpleNamespace(
            field_name="group",
            context=SimpleNamespace(user=self.admin_user),
        )
        export_info = SimpleNamespace(
            field_name="groupExport",
            context=SimpleNamespace(user=self.admin_user),
        )

        with patch("individual.schema.gql_optimizer.query", return_value="optimized") as optimize:
            self.assertEqual(Query.resolve_group(None, list_info), "optimized")
            optimize.assert_called_once()

        with patch("individual.schema.gql_optimizer.query", return_value="optimized") as optimize:
            queryset = Query.resolve_group(None, export_info)

        self.assertNotEqual(queryset, "optimized")
        optimize.assert_not_called()

    def test_group_query_general_permission(self):
        date_created = str(self.group_a.date_created).replace(' ', 'T')
        query_str = f'''query {{
          group(dateCreated_Gte: "{date_created}") {{
            totalCount
            pageInfo {{
              hasNextPage
              hasPreviousPage
              startCursor
              endCursor
            }}
            edges {{
              node {{
                id
                uuid
                code
                head {{
                  id
                  firstName
                  lastName
                }}
              }}
            }}
          }}
        }}'''

        # Anonymous User sees nothing
        response = self.query(query_str)

        content = json.loads(response.content)
        self.assertEqual(content['errors'][0]['message'], 'Unauthorized')

        # IMIS admin sees everything
        response = self.query(
            query_str,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"}
        )
        self.assertResponseNoErrors(response)

        content = json.loads(response.content)
        group_data = content['data']['group']

        group_uuids = list(
            e['node']['uuid'] for e in group_data['edges']
        )
        self.assertTrue(str(self.group_a.uuid) in group_uuids)
        self.assertTrue(str(self.group_b.uuid) in group_uuids)
        self.assertTrue(str(self.group_no_loc.uuid) in group_uuids)

        # Health Enrollment Officier (role=1) sees nothing
        response = self.query(
            query_str,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.med_enroll_officer_token}"}
        )
        content = json.loads(response.content)
        self.assertEqual(content['errors'][0]['message'], 'Unauthorized')

    def test_group_query_row_security(self):
        date_created = str(self.group_a.date_created).replace(' ', 'T')
        query_str = f'''query {{
          group(dateCreated_Gte: "{date_created}") {{
            totalCount
            pageInfo {{
              hasNextPage
              hasPreviousPage
              startCursor
              endCursor
            }}
            edges {{
              node {{
                id
                uuid
                code
                location {{
                  id uuid code name type
                  parent {{
                    id uuid code name type
                    parent {{
                      id uuid code name type
                      parent {{
                        id uuid code name type
                      }}
                    }}
                  }}
                }}
              }}
            }}
          }}
        }}'''

        # SP officer A sees only groups from their assigned districts
        # and groups without location
        response = self.query(
            query_str,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.dist_a_user_token}"}
        )
        self.assertResponseNoErrors(response)

        content = json.loads(response.content)
        group_data = content['data']['group']

        group_uuids = list(
            e['node']['uuid'] for e in group_data['edges']
        )
        self.assertTrue(str(self.group_a.uuid) in group_uuids)
        self.assertFalse(str(self.group_b.uuid) in group_uuids)
        self.assertTrue(str(self.group_no_loc.uuid) in group_uuids)

        # SP officer B sees only group from their assigned district
        # and groups without location
        response = self.query(
            query_str,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.dist_b_user_token}"}
        )
        self.assertResponseNoErrors(response)

        content = json.loads(response.content)
        group_data = content['data']['group']

        group_uuids = list(
            e['node']['uuid'] for e in group_data['edges']
        )
        self.assertFalse(str(self.group_a.uuid) in group_uuids)
        self.assertTrue(str(self.group_b.uuid) in group_uuids)
        self.assertTrue(str(self.group_no_loc.uuid) in group_uuids)

    def test_group_query_filter_by_location(self):
        date_created = str(self.group_a.date_created).replace(' ', 'T')
        query_str = f'''query {{
          group(
            dateCreated_Gte: "{date_created}",
            parentLocation: "{self.village_a.uuid}",
            parentLocationLevel: 3
        ) {{
            edges {{
              node {{
                uuid
              }}
            }}
          }}
        }}'''

        response = self.query(
            query_str,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"}
        )
        self.assertResponseNoErrors(response)

        content = json.loads(response.content)
        group_data = content['data']['group']

        group_uuids = list(
            e['node']['uuid'] for e in group_data['edges']
        )
        self.assertTrue(str(self.group_a.uuid) in group_uuids)
        self.assertFalse(str(self.group_b.uuid) in group_uuids)
        self.assertFalse(str(self.group_no_loc.uuid) in group_uuids)

        # Create another group whose village is in the same ward as village a
        other_village_dist_a = create_test_village()
        other_village_dist_a.parent = self.village_a.parent
        other_village_dist_a.save()
        other_ward_a_group = create_group(self.admin_user.username, {
            'location': other_village_dist_a,
        })

        # query goes up one loc level
        query_str = query_str.replace(
            str(self.village_a.uuid), str(self.village_a.parent.uuid)
        ).replace(
            "parentLocationLevel: 3", "parentLocationLevel: 2"
        )

        response = self.query(
            query_str,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"}
        )
        self.assertResponseNoErrors(response)

        content = json.loads(response.content)
        group_data = content['data']['group']

        group_uuids = list(
            e['node']['uuid'] for e in group_data['edges']
        )
        self.assertTrue(str(self.group_a.uuid) in group_uuids)
        self.assertTrue(str(other_ward_a_group.uuid) in group_uuids)
        self.assertFalse(str(self.group_b.uuid) in group_uuids)
        self.assertFalse(str(self.group_no_loc.uuid) in group_uuids)

    def test_group_query_filter_by_location_is_null(self):
        date_created = str(self.group_a.date_created).replace(' ', 'T')
        query_str = f'''query {{
          group(
            dateCreated_Gte: "{date_created}",
            location_Isnull: true,
        ) {{
            edges {{
              node {{
                uuid
              }}
            }}
          }}
        }}'''

        response = self.query(
            query_str,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"}
        )
        self.assertResponseNoErrors(response)

        content = json.loads(response.content)
        group_data = content['data']['group']

        group_uuids = list(
            e['node']['uuid'] for e in group_data['edges']
        )
        self.assertFalse(str(self.group_a.uuid) in group_uuids)
        self.assertFalse(str(self.group_b.uuid) in group_uuids)
        self.assertTrue(str(self.group_no_loc.uuid) in group_uuids)

    def test_group_history_query_row_security(self):
        def send_group_history_query(group_uuid, as_user_token):
            query_str = f'''query {{
              groupHistory(
                isDeleted: false,
                id: "{group_uuid}",
                first: 10,
                orderBy: ["-version"]
              ) {{
                totalCount
                pageInfo {{
                  hasNextPage
                  hasPreviousPage
                  startCursor
                  endCursor
                }}
                edges {{
                  node {{
                    id
                    isDeleted
                    dateCreated
                    dateUpdated
                    code
                    jsonExt
                    version
                    userUpdated {{
                      username
                    }}
                  }}
                }}
              }}
            }}'''

            return self.query(
                query_str,
                headers={"HTTP_AUTHORIZATION": f"Bearer {as_user_token}"}
            )

        # SP officer A sees only group from their assigned districts and
        # groups without location
        permitted_uuids = [
            self.group_a.uuid,
            self.group_no_loc.uuid,
        ]

        not_permitted_uuids = [
            self.group_b.uuid,
        ]

        for uuid in permitted_uuids:
            response = send_group_history_query(uuid, self.dist_a_user_token)
            self.assertResponseNoErrors(response)
            content = json.loads(response.content)
            self.assertTrue(content['data']['groupHistory']['totalCount'] > 0)

        for uuid in not_permitted_uuids:
            response = send_group_history_query(uuid, self.dist_a_user_token)
            self.assertResponseNoErrors(response)
            content = json.loads(response.content)
            self.assertEqual(content['data']['groupHistory']['totalCount'], 0)

        # SP officer B sees only group from their assigned district and
        # groups without location
        permitted_uuids = [
            self.group_b.uuid,
            self.group_no_loc.uuid,
        ]

        not_permitted_uuids = [
            self.group_a.uuid,
        ]

        for uuid in permitted_uuids:
            response = send_group_history_query(uuid, self.dist_b_user_token)
            self.assertResponseNoErrors(response)
            content = json.loads(response.content)
            self.assertTrue(content['data']['groupHistory']['totalCount'] > 0)

        for uuid in not_permitted_uuids:
            response = send_group_history_query(uuid, self.dist_b_user_token)
            self.assertResponseNoErrors(response)
            content = json.loads(response.content)
            self.assertEqual(content['data']['groupHistory']['totalCount'], 0)

    def test_individual_query_general_permission(self):
        date_created = str(self.individual_a.date_created).replace(' ', 'T')
        query_str = f'''query {{
          individual(dateCreated_Gte: "{date_created}") {{
            totalCount
            pageInfo {{
              hasNextPage
              hasPreviousPage
              startCursor
              endCursor
            }}
            edges {{
              node {{
                id
                uuid
                firstName
                lastName
                dob
              }}
            }}
          }}
        }}'''

        # Anonymous User sees nothing
        response = self.query(query_str)

        content = json.loads(response.content)
        self.assertEqual(content['errors'][0]['message'], 'Unauthorized')

        # IMIS admin sees everything
        response = self.query(
            query_str,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"}
        )
        self.assertResponseNoErrors(response)

        content = json.loads(response.content)
        individual_data = content['data']['individual']

        individual_uuids = list(
            e['node']['uuid'] for e in individual_data['edges']
        )
        self.assertTrue(str(self.individual_a.uuid) in individual_uuids)
        self.assertTrue(str(self.individual_b.uuid) in individual_uuids)
        self.assertTrue(str(self.individual_a_no_group.uuid) in individual_uuids)
        self.assertTrue(str(self.individual_no_loc.uuid) in individual_uuids)
        self.assertTrue(str(self.individual_no_loc_no_group.uuid) in individual_uuids)

        # Health Enrollment Officier (role=1) sees nothing
        response = self.query(
            query_str,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.med_enroll_officer_token}"}
        )
        content = json.loads(response.content)
        self.assertEqual(content['errors'][0]['message'], 'Unauthorized')

    def test_primary_recipient_only_filter(self):
        self.group_individual_a.recipient_type = GroupIndividual.RecipientType.PRIMARY
        self.group_individual_a.json_ext = {"primary_worker": True}
        self.group_a.json_ext = {**(self.group_a.json_ext or {}), "validation_status": "VERIFIED"}
        self.group_a.save(username=self.admin_user.username)
        self.group_individual_a.save(username=self.admin_user.username)

        response = self.query(
            '''query {
              individual(primaryRecipientOnly: true, first: 100) {
                edges {
                  node {
                    uuid
                  }
                }
              }
            }''',
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"},
        )
        self.assertResponseNoErrors(response)

        content = json.loads(response.content)
        individual_uuids = [
            edge['node']['uuid']
            for edge in content['data']['individual']['edges']
        ]
        self.assertEqual(individual_uuids, [str(self.individual_a.uuid)])

    def test_group_primary_recipient_export_requires_verified_individual(self):
        self.group_individual_a.json_ext = {"primary_worker": True}
        self.group_individual_a.save(username=self.admin_user.username)
        self.group_a.json_ext = {**(self.group_a.json_ext or {}), "validation_status": "VERIFIED"}
        self.group_a.save(username=self.admin_user.username)
        self.individual_a.json_ext = {
            **(self.individual_a.json_ext or {}),
            "validation_status": "PENDING",
        }
        self.individual_a.save(username=self.admin_user.username)
        query = f'''query {{
          group(name: "{self.group_a.code}", primaryRecipientOnly: true) {{
            edges {{ node {{ uuid }} }}
          }}
        }}'''

        response = self.query(
            query,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"},
        )
        self.assertResponseNoErrors(response)
        content = json.loads(response.content)
        self.assertEqual(content["data"]["group"]["edges"], [])

        self.individual_a.json_ext["validation_status"] = "VERIFIED"
        self.individual_a.save(username=self.admin_user.username)
        response = self.query(
            query,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"},
        )
        self.assertResponseNoErrors(response)
        content = json.loads(response.content)
        self.assertEqual(
            [edge["node"]["uuid"] for edge in content["data"]["group"]["edges"]],
            [str(self.group_a.uuid)],
        )

    def test_group_export_with_primary_recipient_data(self):
        self.group_individual_a.json_ext = {"primary_worker": True}
        self.group_individual_a.save(username=self.admin_user.username)
        self.group_a.json_ext = {**(self.group_a.json_ext or {}), "validation_status": "VERIFIED"}
        self.group_a.save(username=self.admin_user.username)
        self.individual_a.json_ext = {
            **(self.individual_a.json_ext or {}),
            "validation_status": "VERIFIED",
        }
        self.individual_a.save(username=self.admin_user.username)

        response = self.query(
            '''query {
              groupExport(
                includePrimaryRecipientData: true,
                primaryRecipientOnly: true,
                fields: ["code", "primaryRecipientFullName"],
                fieldsColumns: "{}"
              )
            }''',
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"},
        )
        self.assertResponseNoErrors(response)

    def test_group_query_with_primary_recipient(self):
        self.group_individual_a.json_ext = {"primary_worker": True}
        self.group_individual_a.save(username=self.admin_user.username)
        self.group_a.json_ext = {**(self.group_a.json_ext or {}), "validation_status": "VERIFIED"}
        self.group_a.save(username=self.admin_user.username)

        response = self.query(
            '''query {
              group(first: 10) {
                edges { node { code primaryRecipient { firstName } } }
              }
            }''',
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"},
        )
        self.assertResponseNoErrors(response)

    def test_group_query_household_filters(self):
        self.group_a.json_ext = {
            **(self.group_a.json_ext or {}),
            "validation_status": "VERIFIED",
            "sector": "Agriculture",
        }
        self.group_a.save(username=self.admin_user.username)
        self.group_individual_a.recipient_type = GroupIndividual.RecipientType.PRIMARY
        self.group_individual_a.json_ext = {"primary_worker": True}
        self.group_individual_a.save(username=self.admin_user.username)
        self.individual_a.json_ext = {
            **(self.individual_a.json_ext or {}),
            "validation_status": "VERIFIED",
        }
        self.individual_a.save(username=self.admin_user.username)

        response = self.query(
            f'''query {{
              group(
                name: "{self.group_a.code}",
                validationStatus: "VERIFIED",
                sector: "agric",
                primaryRecipientOnly: true
              ) {{
                edges {{ node {{ uuid }} }}
              }}
            }}''',
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"},
        )
        self.assertResponseNoErrors(response)

        content = json.loads(response.content)
        group_uuids = [
            edge['node']['uuid']
            for edge in content['data']['group']['edges']
        ]
        self.assertEqual(group_uuids, [str(self.group_a.uuid)])

    def test_primary_recipient_export_data_keeps_groups_without_a_primary(self):
        response = self.query(
            '''query {
              group(includePrimaryRecipientData: true, first: 100) {
                edges { node { uuid } }
              }
            }''',
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"},
        )
        self.assertResponseNoErrors(response)

        content = json.loads(response.content)
        group_uuids = [
            edge['node']['uuid']
            for edge in content['data']['group']['edges']
        ]
        self.assertIn(str(self.group_no_loc.uuid), group_uuids)

    def test_individual_query_row_security(self):
        date_created = str(self.individual_a.date_created).replace(' ', 'T')
        query_str = f'''query {{
          individual(dateCreated_Gte: "{date_created}") {{
            totalCount
            pageInfo {{
              hasNextPage
              hasPreviousPage
              startCursor
              endCursor
            }}
            edges {{
              node {{
                id
                uuid
                firstName
                lastName
                dob
                location {{
                  id uuid code name type
                  parent {{
                    id uuid code name type
                    parent {{
                      id uuid code name type
                      parent {{
                        id uuid code name type
                      }}
                    }}
                  }}
                }}
              }}
            }}
          }}
        }}'''

        # SP officer A sees only individual from their assigned districts
        # individuals without location, and individuals whose group has no location
        response = self.query(
            query_str,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.dist_a_user_token}"}
        )
        self.assertResponseNoErrors(response)

        content = json.loads(response.content)
        individual_data = content['data']['individual']

        individual_uuids = list(
            e['node']['uuid'] for e in individual_data['edges']
        )
        self.assertTrue(str(self.individual_a.uuid) in individual_uuids)
        self.assertFalse(str(self.individual_b.uuid) in individual_uuids)
        self.assertTrue(str(self.individual_a_no_group.uuid) in individual_uuids)
        self.assertTrue(str(self.individual_no_loc.uuid) in individual_uuids)
        self.assertTrue(str(self.individual_no_loc_no_group.uuid) in individual_uuids)

        # SP officer B sees only individual from their assigned district,
        # individuals without location, and individuals whose group has no location
        response = self.query(
            query_str,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.dist_b_user_token}"}
        )
        self.assertResponseNoErrors(response)

        content = json.loads(response.content)
        individual_data = content['data']['individual']

        individual_uuids = list(
            e['node']['uuid'] for e in individual_data['edges']
        )
        self.assertFalse(str(self.individual_a.uuid) in individual_uuids)
        self.assertTrue(str(self.individual_b.uuid) in individual_uuids)
        self.assertFalse(str(self.individual_a_no_group.uuid) in individual_uuids)
        self.assertTrue(str(self.individual_no_loc.uuid) in individual_uuids)
        self.assertTrue(str(self.individual_no_loc_no_group.uuid) in individual_uuids)

    def test_individual_query_filter_by_location(self):
        date_created = str(self.individual_a.date_created).replace(' ', 'T')
        query_str = f'''query {{
          individual(
            dateCreated_Gte: "{date_created}",
            parentLocation: "{self.village_a.uuid}",
            parentLocationLevel: 3
          ) {{
            edges {{
              node {{
                uuid
              }}
            }}
          }}
        }}'''

        response = self.query(
            query_str,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"}
        )
        self.assertResponseNoErrors(response)

        content = json.loads(response.content)
        individual_data = content['data']['individual']

        individual_uuids = list(
            e['node']['uuid'] for e in individual_data['edges']
        )
        self.assertTrue(str(self.individual_a.uuid) in individual_uuids)
        self.assertTrue(str(self.individual_a_no_group.uuid) in individual_uuids)
        self.assertFalse(str(self.individual_b.uuid) in individual_uuids)
        self.assertFalse(str(self.individual_no_loc.uuid) in individual_uuids)
        self.assertFalse(str(self.individual_no_loc_no_group.uuid) in individual_uuids)

        # Create another individual whose village is in the same district as village a
        other_village_dist_a = create_test_village()
        district_a = self.village_a.parent.parent
        other_village_dist_a.parent.parent = district_a
        other_village_dist_a.parent.save()
        other_dist_a_individual = create_individual(self.admin_user.username, {
            'location': other_village_dist_a,
        })

        # query goes up two loc levels
        query_str = query_str.replace(
            str(self.village_a.uuid), str(district_a.uuid)
        ).replace(
            "parentLocationLevel: 3", "parentLocationLevel: 1"
        )

        response = self.query(
            query_str,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"}
        )
        self.assertResponseNoErrors(response)

        content = json.loads(response.content)
        individual_data = content['data']['individual']

        individual_uuids = list(
            e['node']['uuid'] for e in individual_data['edges']
        )
        self.assertTrue(str(self.individual_a.uuid) in individual_uuids)
        self.assertTrue(str(self.individual_a_no_group.uuid) in individual_uuids)
        self.assertTrue(str(other_dist_a_individual.uuid) in individual_uuids)
        self.assertFalse(str(self.individual_b.uuid) in individual_uuids)
        self.assertFalse(str(self.individual_no_loc.uuid) in individual_uuids)
        self.assertFalse(str(self.individual_no_loc_no_group.uuid) in individual_uuids)

    def test_individual_query_filter_by_location_is_null(self):
        date_created = str(self.individual_a.date_created).replace(' ', 'T')
        query_str = f'''query {{
          individual(
            dateCreated_Gte: "{date_created}",
            location_Isnull: true
          ) {{
            edges {{
              node {{
                uuid
              }}
            }}
          }}
        }}'''

        response = self.query(
            query_str,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"}
        )
        self.assertResponseNoErrors(response)

        content = json.loads(response.content)
        individual_data = content['data']['individual']

        individual_uuids = list(
            e['node']['uuid'] for e in individual_data['edges']
        )
        self.assertFalse(str(self.individual_a.uuid) in individual_uuids)
        self.assertFalse(str(self.individual_a_no_group.uuid) in individual_uuids)
        self.assertFalse(str(self.individual_b.uuid) in individual_uuids)
        self.assertTrue(str(self.individual_no_loc.uuid) in individual_uuids)
        self.assertTrue(str(self.individual_no_loc_no_group.uuid) in individual_uuids)

    def test_individual_query_with_group(self):
        date_created = str(self.individual_a.date_created).replace(' ', 'T')
        query_str = f'''query {{
          individual(dateCreated_Gte: "{date_created}", groupId: "{self.group_a.id}") {{
            totalCount
            pageInfo {{
              hasNextPage
              hasPreviousPage
              startCursor
              endCursor
            }}
            edges {{
              node {{
                id
                uuid
                firstName
                lastName
                dob
              }}
            }}
          }}
        }}'''

        response = self.query(
            query_str,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"}
        )
        self.assertResponseNoErrors(response)

        content = json.loads(response.content)
        individual_data = content['data']['individual']

        individual_uuids = list(
            e['node']['uuid'] for e in individual_data['edges']
        )
        self.assertTrue(str(self.individual_a.uuid) in individual_uuids)
        self.assertFalse(str(self.individual_no_loc.uuid) in individual_uuids)
        self.assertFalse(str(self.individual_b.uuid) in individual_uuids)
        self.assertFalse(str(self.individual_a_no_group.uuid) in individual_uuids)

    def test_individual_history_query_row_security(self):
        def send_individual_history_query(individual_uuid, as_user_token):
            query_str = f'''query {{
              individualHistory(
                isDeleted: false,
                id: "{individual_uuid}",
                first: 10,
                orderBy: ["-version"]
              ) {{
                totalCount
                pageInfo {{
                  hasNextPage
                  hasPreviousPage
                  startCursor
                  endCursor
                }}
                edges {{
                  node {{
                    id
                    isDeleted
                    dateCreated
                    dateUpdated
                    firstName
                    lastName
                    dob
                    jsonExt
                    version
                    userUpdated {{
                      username
                    }}
                  }}
                }}
              }}
            }}'''

            return self.query(
                query_str,
                headers={"HTTP_AUTHORIZATION": f"Bearer {as_user_token}"}
            )

        # SP officer A sees only individual from their assigned districts
        # individuals wihtout location, and individuals whose group has no location
        permitted_uuids = [
            self.individual_a.uuid,
            self.individual_a_no_group.uuid,
            self.individual_no_loc.uuid,
            self.individual_no_loc_no_group.uuid,
        ]

        not_permitted_uuids = [
            self.individual_b.uuid,
        ]

        for uuid in permitted_uuids:
            response = send_individual_history_query(uuid, self.dist_a_user_token)
            self.assertResponseNoErrors(response)
            content = json.loads(response.content)
            self.assertTrue(content['data']['individualHistory']['totalCount'] > 0)

        for uuid in not_permitted_uuids:
            response = send_individual_history_query(uuid, self.dist_a_user_token)
            self.assertResponseNoErrors(response)
            content = json.loads(response.content)
            self.assertEqual(content['data']['individualHistory']['totalCount'], 0)

        # SP officer B sees only individual from their assigned district,
        # individuals without location, and individuals whose group has no location
        permitted_uuids = [
            self.individual_b.uuid,
            self.individual_no_loc_no_group.uuid,
            self.individual_no_loc.uuid,
        ]

        not_permitted_uuids = [
            self.individual_a.uuid,
            self.individual_a_no_group.uuid,
        ]

        for uuid in permitted_uuids:
            response = send_individual_history_query(uuid, self.dist_b_user_token)
            self.assertResponseNoErrors(response)
            content = json.loads(response.content)
            self.assertTrue(content['data']['individualHistory']['totalCount'] > 0)

        for uuid in not_permitted_uuids:
            response = send_individual_history_query(uuid, self.dist_b_user_token)
            self.assertResponseNoErrors(response)
            content = json.loads(response.content)
            self.assertEqual(content['data']['individualHistory']['totalCount'], 0)

    def test_individual_history_can_be_scoped_to_household_membership(self):
        self.individual_a.json_ext["national_id"] = "NID-AFTER-JOINING"
        self.individual_a.save(user=self.admin_user)

        query_str = f'''query {{
          individualHistory(
            groupId: "{self.group_a.id}",
            first: 10,
            orderBy: ["-dateUpdated"]
          ) {{
            edges {{
              node {{
                id
                firstName
              }}
            }}
          }}
        }}'''
        response = self.query(
            query_str,
            headers={"HTTP_AUTHORIZATION": f"Bearer {self.admin_token}"},
        )

        self.assertResponseNoErrors(response)
        content = json.loads(response.content)
        member_ids = {
            edge["node"]["id"]
            for edge in content["data"]["individualHistory"]["edges"]
        }
        self.assertTrue(member_ids)
        self.assertEqual(
            {edge["node"]["firstName"] for edge in content["data"]["individualHistory"]["edges"]},
            {self.individual_a.first_name},
        )

    def test_group_individual_query_row_security(self):
        def send_group_individual_query(group_uuid, as_user_token):
            query_str = f'''query {{
              groupIndividual(
                    group_Id: "{group_uuid}"
                ) {{
                totalCount
                pageInfo {{
                  hasNextPage
                  hasPreviousPage
                  startCursor
                  endCursor
                }}
                edges {{
                  node {{
                    id
                    individual {{
                      id
                      uuid
                      firstName
                      lastName
                      dob
                    }}
                    group {{
                      id
                      code
                    }}
                    role
                    recipientType
                    isDeleted
                    dateCreated
                    dateUpdated
                    jsonExt
                  }}
                }}
              }}
            }}'''

            return self.query(
                query_str,
                headers={"HTTP_AUTHORIZATION": f"Bearer {as_user_token}"}
            )

        # SP officer A sees only group individuals from their assigned districts
        response = send_group_individual_query(self.group_a.uuid, self.dist_a_user_token)
        self.assertResponseNoErrors(response)
        content = json.loads(response.content)
        self.assertEqual(content['data']['groupIndividual']['totalCount'], 1)

        group_data = content['data']['groupIndividual']

        individual_uuids = list(
            e['node']['individual']['uuid'] for e in group_data['edges']
        )
        self.assertTrue(str(self.individual_a.uuid) in individual_uuids)

        # SP officer A shouldn't see group individuals from other districts
        response = send_group_individual_query(self.group_b.uuid, self.dist_a_user_token)
        self.assertResponseNoErrors(response)
        content = json.loads(response.content)
        self.assertEqual(content['data']['groupIndividual']['totalCount'], 0)

        # SP officer B sees only group individuals from their assigned district
        response = send_group_individual_query(self.group_b.uuid, self.dist_b_user_token)
        self.assertResponseNoErrors(response)
        content = json.loads(response.content)
        self.assertEqual(content['data']['groupIndividual']['totalCount'], 1)

        group_data = content['data']['groupIndividual']
        self.assertEqual(str(self.individual_b.uuid), group_data['edges'][0]['node']['individual']['uuid'])

        # SP officer B shouldn't see group individuals from other districts
        response = send_group_individual_query(self.group_a.uuid, self.dist_b_user_token)
        self.assertResponseNoErrors(response)
        content = json.loads(response.content)
        self.assertEqual(content['data']['groupIndividual']['totalCount'], 0)

    def test_group_individual_history_query_row_security(self):
        def send_group_individual_history_query(individual_uuid, as_user_token):
            query_str = f'''query {{
              groupIndividualHistory(
                individual_Id: "{individual_uuid}",
                first: 10,
                orderBy: ["-version"]
              ) {{
                totalCount
                pageInfo {{
                  hasNextPage
                  hasPreviousPage
                  startCursor
                  endCursor
                }}
                edges {{
                  node {{
                    id
                    individual {{
                      id
                      uuid
                      firstName
                      lastName
                      dob
                    }}
                    group {{
                      id
                      code
                    }}
                    isDeleted
                    dateCreated
                    dateUpdated
                    role
                    jsonExt
                    version
                    userUpdated {{
                      username
                    }}
                  }}
                }}
              }}
            }}'''

            return self.query(
                query_str,
                headers={"HTTP_AUTHORIZATION": f"Bearer {as_user_token}"}
            )

        # SP officer A sees only individuals from their assigned districts and
        # from groups without location
        permitted_uuids = [
            self.individual_a.uuid,
            self.individual_no_loc.uuid,
        ]

        not_permitted_uuids = [
            self.individual_b.uuid,
        ]

        for i, uuid in enumerate(permitted_uuids):
            response = send_group_individual_history_query(uuid, self.dist_a_user_token)
            self.assertResponseNoErrors(response)
            content = json.loads(response.content)
            self.assertTrue(
                content['data']['groupIndividualHistory']['totalCount'] > 0,
                f'Expected uuid at position {i} of permitted_uuids to have groupIndividualHistory records, but got 0'
            )

        for uuid in not_permitted_uuids:
            response = send_group_individual_history_query(uuid, self.dist_a_user_token)
            self.assertResponseNoErrors(response)
            content = json.loads(response.content)
            self.assertEqual(content['data']['groupIndividualHistory']['totalCount'], 0)
        # SP officer B sees only group from their assigned district and
        # from groups without location
        permitted_uuids = [
            self.individual_b.uuid,
            self.individual_no_loc.uuid,
        ]

        not_permitted_uuids = [
            self.individual_a.uuid,
        ]

        for uuid in permitted_uuids:
            response = send_group_individual_history_query(uuid, self.dist_b_user_token)
            self.assertResponseNoErrors(response)
            content = json.loads(response.content)
            self.assertTrue(content['data']['groupIndividualHistory']['totalCount'] > 0)

        for uuid in not_permitted_uuids:
            response = send_group_individual_history_query(uuid, self.dist_b_user_token)
            self.assertResponseNoErrors(response)
            content = json.loads(response.content)
            self.assertEqual(content['data']['groupIndividualHistory']['totalCount'], 0)
