"""
Tests for the schema preview and apply API endpoints.

Covers:
- POST /schema/preview/: returns diffs without modifying the DB
- POST /schema/apply/: applies the schema document and returns diffs
- allow_destructive flag behaviour (409 without it, 200 with it)
- Schema document validation (400 for invalid input)
- Circular dependency error (400)
- Unresolvable FK reference error (400)
- Missing / malformed 'schema' key (400)
- Authentication enforced (401 for unauthenticated requests)
- YAML request/response support
"""

import json
from decimal import Decimal
from unittest import mock

import yaml
from django.apps import apps as django_apps
from django.test import TestCase
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

import netbox_custom_objects as nco_pkg
from core.models import ObjectType
from netbox_custom_objects.models import CustomObjectType, CustomObjectTypeConstraint, CustomObjectTypeField
from netbox_custom_objects.schema.exporter import export_cot
from users.models import ObjectPermission
from utilities.testing import create_test_user

from ..base import CustomObjectsTestCase, create_api_token

# ---------------------------------------------------------------------------
# Base for schema API tests
# ---------------------------------------------------------------------------


class _SchemaAPIMixin(CustomObjectsTestCase):
    """An authenticated API client and helper shortcuts, for a TestCase or TransactionTestCase."""

    def setUp(self):
        super().setUp()
        self.user = create_test_user('schema_api_user')
        self.token = create_api_token(self.user)
        try:
            token_key = self.token.token  # NetBox ≥ 4.5
        except AttributeError:
            token_key = self.token.key
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {token_key}')
        # Previewing a document describes existing types, so it needs view permission on them.
        perm = ObjectPermission.objects.create(name='schema_view_cot_perm', actions=['view'])
        perm.users.add(self.user)
        perm.object_types.add(ObjectType.objects.get_for_model(CustomObjectType))

    def _grant_apply_permissions(self):
        """Add and change on types, plus add, change and delete on their fields and constraints."""
        for model, actions in (
            (CustomObjectType, ['add', 'change']),
            (CustomObjectTypeField, ['add', 'change', 'delete']),
            (CustomObjectTypeConstraint, ['add', 'change', 'delete']),
        ):
            perm = ObjectPermission.objects.create(name=f'schema_apply_{model._meta.model_name}', actions=actions)
            perm.users.add(self.user)
            perm.object_types.add(ObjectType.objects.get_for_model(model))

    def _grant(self, model, actions, constraints=None):
        perm = ObjectPermission.objects.create(
            name=f'{model._meta.model_name}-{"-".join(actions)}',
            actions=actions,
            constraints=constraints,
        )
        perm.users.add(self.user)
        perm.object_types.add(ObjectType.objects.get_for_model(model))

    @property
    def preview_url(self):
        return reverse('plugins-api:netbox_custom_objects-api:schema-preview')

    @property
    def apply_url(self):
        return reverse('plugins-api:netbox_custom_objects-api:schema-apply')

    def _apply_body(self, schema_doc, allow_destructive=False):
        return {'schema': schema_doc, 'allow_destructive': allow_destructive}

    @staticmethod
    def _next_field_id(cot):
        # next_schema_id stores the *last assigned* ID; +1 is the next available one,
        # mirroring the auto-assign logic in CustomObjectTypeField.save().
        return cot.next_schema_id + 1


class _SchemaAPIBase(_SchemaAPIMixin, TestCase):
    """Base class for the schema API tests."""


# ---------------------------------------------------------------------------
# Preview endpoint
# ---------------------------------------------------------------------------


class SchemaPreviewTestCase(_SchemaAPIBase):
    """POST /schema/preview/ returns a diff without touching the DB."""

    def setUp(self):
        super().setUp()
        self.cot = self.create_custom_object_type(name='previewcot', slug='preview-cot')
        self.field = self.create_custom_object_type_field(
            self.cot,
            name='alpha',
            type='text',
        )

    def test_preview_returns_200(self):
        type_def = export_cot(self.cot)
        resp = self.client.post(
            self.preview_url,
            data={'schema_version': '1', 'types': [type_def]},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

    def test_preview_response_contains_diffs_key(self):
        type_def = export_cot(self.cot)
        resp = self.client.post(
            self.preview_url,
            data={'schema_version': '1', 'types': [type_def]},
            format='json',
        )
        self.assertIn('diffs', resp.data)

    def test_preview_noop_has_no_changes(self):
        type_def = export_cot(self.cot)
        resp = self.client.post(
            self.preview_url,
            data={'schema_version': '1', 'types': [type_def]},
            format='json',
        )
        self.assertEqual(len(resp.data['diffs']), 1)
        self.assertFalse(resp.data['diffs'][0]['has_changes'])

    def test_preview_detects_field_add(self):
        self.cot.refresh_from_db()
        type_def = export_cot(self.cot)
        next_id = self._next_field_id(self.cot)
        type_def['fields'].append({'id': next_id, 'name': 'beta', 'type': 'text'})
        resp = self.client.post(
            self.preview_url,
            data={'schema_version': '1', 'types': [type_def]},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        diff = resp.data['diffs'][0]
        self.assertTrue(diff['has_changes'])
        ops = [fc['op'] for fc in diff['field_changes']]
        self.assertIn('add', ops)

    def test_preview_detects_field_alter(self):
        type_def = export_cot(self.cot)
        for f in type_def['fields']:
            if f['name'] == 'alpha':
                f['description'] = 'Changed'
        resp = self.client.post(
            self.preview_url,
            data={'schema_version': '1', 'types': [type_def]},
            format='json',
        )
        diff = resp.data['diffs'][0]
        self.assertTrue(diff['has_changes'])
        alter_ops = [fc for fc in diff['field_changes'] if fc['op'] == 'alter']
        self.assertEqual(len(alter_ops), 1)
        self.assertIn('description', alter_ops[0]['changed_attrs'])

    def test_preview_does_not_modify_db(self):
        self.cot.refresh_from_db()
        type_def = export_cot(self.cot)
        next_id = self._next_field_id(self.cot)
        type_def['fields'].append({'id': next_id, 'name': 'ghost', 'type': 'text'})
        self.client.post(
            self.preview_url,
            data={'schema_version': '1', 'types': [type_def]},
            format='json',
        )
        # Field must NOT have been created.
        self.assertFalse(self.cot.fields.filter(name='ghost').exists())

    def test_preview_new_cot_reports_is_new(self):
        schema_doc = {
            'schema_version': '1',
            'types': [{'name': 'brandnew', 'slug': 'brand-new'}],
        }
        resp = self.client.post(self.preview_url, data=schema_doc, format='json')
        self.assertTrue(resp.data['diffs'][0]['is_new'])

    def test_preview_unauthenticated_returns_403_or_401(self):
        anon = APIClient()
        type_def = export_cot(self.cot)
        resp = anon.post(
            self.preview_url,
            data={'schema_version': '1', 'types': [type_def]},
            format='json',
        )
        self.assertIn(resp.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_preview_invalid_schema_doc_returns_400(self):
        # schema_version must be "1" (const in cot_schema_v1.json)
        resp = self.client.post(
            self.preview_url,
            data={'schema_version': '99', 'types': [{'name': 'x', 'slug': 'x'}]},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_preview_model_slugs(self):
        """Any slug the model accepts round-trips through export and preview."""
        for i, slug in enumerate(('country_products', 'Country-Products', 'x' * 100)):
            with self.subTest(slug=slug):
                cot = self.create_custom_object_type(name=f'slug_type_{i}', slug=slug)
                resp = self.client.post(
                    self.preview_url,
                    data={'schema_version': '1', 'types': [export_cot(cot)]},
                    format='json',
                )
                self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
                self.assertFalse(resp.data['diffs'][0]['has_changes'])

    def test_preview_reference_to_mixed_case_slug(self):
        target = self.create_custom_object_type(name='mixed_case_target', slug='Mixed-Case_Target')
        source = self.create_custom_object_type(name='mixed_case_source', slug='mixed-case-source')
        self.create_custom_object_type_field(
            source, name='target', type='object', related_object_type=target.object_type
        )
        type_def = export_cot(source)
        self.assertEqual(type_def['fields'][0]['related_object_type'], 'custom-objects/Mixed-Case_Target')
        resp = self.client.post(self.preview_url, data={'schema_version': '1', 'types': [type_def]}, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertFalse(resp.data['diffs'][0]['has_changes'])

    def test_preview_invalid_slug_returns_400(self):
        for slug in ('country.products', 'x' * 101):
            with self.subTest(slug=slug):
                resp = self.client.post(
                    self.preview_url,
                    data={'schema_version': '1', 'types': [{'name': 'bad_slug', 'slug': slug}]},
                    format='json',
                )
                self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(resp.data['schema_errors'][0]['path'], ['types', '0', 'slug'])

    def test_preview_destructive_change_does_not_raise_error(self):
        """Preview reports has_destructive_changes=True but does NOT raise 409."""
        schema_id = self.field.schema_id
        type_def = export_cot(self.cot)
        type_def['fields'] = []
        type_def.setdefault('removed_fields', []).append({'id': schema_id, 'name': 'alpha', 'type': 'text'})
        resp = self.client.post(
            self.preview_url,
            data={'schema_version': '1', 'types': [type_def]},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data['diffs'][0]['has_destructive_changes'])


# ---------------------------------------------------------------------------
# Apply endpoint
# ---------------------------------------------------------------------------


class SchemaPreviewFieldNameTestCase(_SchemaAPIBase):
    """POST /schema/preview/ reports a field added under a reserved name, or renamed to one."""

    def setUp(self):
        super().setUp()
        self.cot = self.create_custom_object_type(name='quota', slug='quota')
        self.field = self.create_custom_object_type_field(self.cot, name='amount', type='integer')

    def _preview(self, type_def):
        return self.client.post(self.preview_url, data={'schema_version': '1', 'types': [type_def]}, format='json')

    def test_added_field(self):
        type_def = export_cot(self.cot)
        type_def['fields'].append({'id': self._next_field_id(self.cot), 'name': 'limit', 'type': 'integer'})
        resp = self._preview(type_def)
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp.data['error'], 'invalid_field')
        self.assertIn('Field name "limit" is reserved', resp.data['detail'])

    def test_renamed_field(self):
        type_def = export_cot(self.cot)
        type_def['fields'][0]['name'] = 'limit'
        resp = self._preview(type_def)
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp.data['error'], 'invalid_field')

    def test_existing_field_with_reserved_name(self):
        CustomObjectTypeField.objects.filter(pk=self.field.pk).update(name='limit')
        self.assertEqual(self._preview(export_cot(self.cot)).status_code, status.HTTP_200_OK)


class SchemaApplyTestCase(_SchemaAPIBase):
    """POST /schema/apply/ applies the schema document atomically."""

    def setUp(self):
        super().setUp()
        self._grant_apply_permissions()

    def test_apply_new_cot_returns_200(self):
        schema_doc = {
            'schema_version': '1',
            'types': [{'name': 'applynew', 'slug': 'apply-new'}],
        }
        resp = self.client.post(
            self.apply_url,
            data=self._apply_body(schema_doc),
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data['applied'])

    def test_apply_new_cot_with_underscore_slug(self):
        schema_doc = {
            'schema_version': '1',
            'types': [{'name': 'country_product', 'slug': 'country_products'}],
        }
        resp = self.client.post(self.apply_url, data=self._apply_body(schema_doc), format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        cot = CustomObjectType.objects.get(slug='country_products')
        self.assertEqual(cot.name, 'country_product')

    def test_apply_multi_column_type_change_returns_400(self):
        cot = self.create_custom_object_type(name='applyretype', slug='apply-retype')
        field = self.create_custom_object_type_field(cot, name='loc', type='text')
        type_def = export_cot(cot)
        type_def['fields'][0]['type'] = 'coordinates'
        resp = self.client.post(
            self.apply_url,
            data=self._apply_body({'schema_version': '1', 'types': [type_def]}),
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp.data['error'], 'unsupported_type_change')
        field.refresh_from_db()
        self.assertEqual(field.type, 'text')

    def test_apply_reserved_field_name_returns_400(self):
        schema_doc = {
            'schema_version': '1',
            'types': [{'name': 'widget', 'slug': 'widget', 'fields': [{'id': 1, 'name': 'objects', 'type': 'json'}]}],
        }
        resp = self.client.post(self.apply_url, data=self._apply_body(schema_doc), format='json')
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp.data['error'], 'invalid_field')
        self.assertIn('Field name "objects" is reserved', resp.data['detail'])
        self.assertFalse(CustomObjectType.objects.filter(slug='widget').exists())

    def test_apply_new_cot_creates_cot_in_db(self):
        schema_doc = {
            'schema_version': '1',
            'types': [{'name': 'applynew2', 'slug': 'apply-new-2'}],
        }
        self.client.post(self.apply_url, data=self._apply_body(schema_doc), format='json')
        self.assertTrue(CustomObjectType.objects.filter(slug='apply-new-2').exists())

    def test_apply_response_contains_diffs(self):
        cot = self.create_custom_object_type(name='applydiff', slug='apply-diff')
        type_def = export_cot(cot)
        resp = self.client.post(
            self.apply_url,
            data=self._apply_body({'schema_version': '1', 'types': [type_def]}),
            format='json',
        )
        self.assertIn('diffs', resp.data)
        self.assertEqual(len(resp.data['diffs']), 1)
        self.assertEqual(resp.data['diffs'][0]['slug'], 'apply-diff')

    def test_apply_adds_field(self):
        cot = self.create_custom_object_type(name='applyfield', slug='apply-field')
        self.create_custom_object_type_field(cot, name='exists', type='text')
        cot.refresh_from_db()
        type_def = export_cot(cot)
        next_id = self._next_field_id(cot)
        type_def['fields'].append({'id': next_id, 'name': 'added', 'type': 'text'})
        schema_doc = {'schema_version': '1', 'types': [type_def]}
        resp = self.client.post(self.apply_url, data=self._apply_body(schema_doc), format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(cot.fields.filter(name='added').exists())

    def test_apply_without_allow_destructive_returns_409(self):
        cot = self.create_custom_object_type(name='applydest', slug='apply-dest')
        field = self.create_custom_object_type_field(cot, name='bye', type='text')
        sid = field.schema_id
        type_def = export_cot(cot)
        type_def['fields'] = []
        type_def['removed_fields'] = [{'id': sid, 'name': 'bye', 'type': 'text'}]
        schema_doc = {'schema_version': '1', 'types': [type_def]}
        resp = self.client.post(self.apply_url, data=self._apply_body(schema_doc), format='json')
        self.assertEqual(resp.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(resp.data['error'], 'destructive_changes')

    def test_apply_409_includes_destructive_slugs(self):
        cot = self.create_custom_object_type(name='applyslug', slug='apply-slug')
        field = self.create_custom_object_type_field(cot, name='gone', type='text')
        sid = field.schema_id
        type_def = export_cot(cot)
        type_def['fields'] = []
        type_def['removed_fields'] = [{'id': sid, 'name': 'gone', 'type': 'text'}]
        schema_doc = {'schema_version': '1', 'types': [type_def]}
        resp = self.client.post(self.apply_url, data=self._apply_body(schema_doc), format='json')
        self.assertIn('apply-slug', resp.data['destructive_slugs'])

    def test_apply_409_does_not_remove_field(self):
        cot = self.create_custom_object_type(name='applyguard', slug='apply-guard')
        field = self.create_custom_object_type_field(cot, name='keep', type='text')
        sid = field.schema_id
        type_def = export_cot(cot)
        type_def['fields'] = []
        type_def['removed_fields'] = [{'id': sid, 'name': 'keep', 'type': 'text'}]
        schema_doc = {'schema_version': '1', 'types': [type_def]}
        self.client.post(self.apply_url, data=self._apply_body(schema_doc), format='json')
        self.assertTrue(cot.fields.filter(schema_id=sid).exists())

    def test_apply_with_allow_destructive_removes_field(self):
        cot = self.create_custom_object_type(name='applyrm', slug='apply-rm')
        field = self.create_custom_object_type_field(cot, name='victim', type='text')
        sid = field.schema_id
        type_def = export_cot(cot)
        type_def['fields'] = []
        type_def['removed_fields'] = [{'id': sid, 'name': 'victim', 'type': 'text'}]
        schema_doc = {'schema_version': '1', 'types': [type_def]}
        resp = self.client.post(
            self.apply_url,
            data=self._apply_body(schema_doc, allow_destructive=True),
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertFalse(cot.fields.filter(schema_id=sid).exists())

    def test_apply_missing_schema_key_returns_400(self):
        resp = self.client.post(
            self.apply_url,
            data={'allow_destructive': False},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_apply_schema_not_a_dict_returns_400(self):
        resp = self.client.post(
            self.apply_url,
            data={'schema': 'not a dict', 'allow_destructive': False},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_apply_unauthenticated_returns_403_or_401(self):
        anon = APIClient()
        resp = anon.post(
            self.apply_url,
            data=self._apply_body({'schema_version': '1', 'types': []}),
            format='json',
        )
        self.assertIn(resp.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_apply_unresolvable_object_type_returns_400(self):
        cot = self.create_custom_object_type(name='applyrotfail', slug='apply-rot-fail')
        self.create_custom_object_type_field(cot, name='ok', type='text')
        cot.refresh_from_db()
        type_def = export_cot(cot)
        next_id = self._next_field_id(cot)
        type_def['fields'].append(
            {
                'id': next_id,
                'name': 'bad_obj',
                'type': 'object',
                'related_object_type': 'does/notexist',
            }
        )
        schema_doc = {'schema_version': '1', 'types': [type_def]}
        resp = self.client.post(self.apply_url, data=self._apply_body(schema_doc), format='json')
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp.data['error'], 'unresolvable_reference')

    def test_apply_invalid_constraint_field_reference_returns_400(self):
        cot = self.create_custom_object_type(name='applyrule', slug='apply-rule')
        low = self.create_custom_object_type_field(cot, name='low', type='integer')
        high = self.create_custom_object_type_field(cot, name='high', type='integer')
        cot.refresh_from_db()
        type_def = export_cot(cot)
        for ref in ([low.schema_id], True):
            with self.subTest(ref=ref):
                rule = [{'field': high.schema_id, 'lookup': 'gt', 'value': {'field': ref}}]
                type_def['constraints'] = [{'name': 'high_above_low', 'type': 'check', 'rule': rule}]
                schema_doc = {'schema_version': '1', 'types': [type_def]}
                resp = self.client.post(self.apply_url, data=self._apply_body(schema_doc), format='json')
                self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(resp.data['error'], 'invalid_constraint')
        self.assertFalse(cot.constraints.exists())

    def test_apply_unresolvable_choice_set_returns_400(self):
        cot = self.create_custom_object_type(name='applycsfail', slug='apply-cs-fail')
        self.create_custom_object_type_field(cot, name='ok', type='text')
        cot.refresh_from_db()
        type_def = export_cot(cot)
        next_id = self._next_field_id(cot)
        type_def['fields'].append(
            {
                'id': next_id,
                'name': 'bad_sel',
                'type': 'select',
                'choice_set': 'NoSuchSet',
            }
        )
        schema_doc = {'schema_version': '1', 'types': [type_def]}
        resp = self.client.post(self.apply_url, data=self._apply_body(schema_doc), format='json')
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp.data['error'], 'unresolvable_reference')

    def test_apply_schema_document_persisted_after_apply(self):
        cot = self.create_custom_object_type(name='applydoccheck', slug='apply-doc-check')
        type_def = export_cot(cot)
        schema_doc = {'schema_version': '1', 'types': [type_def]}
        self.client.post(self.apply_url, data=self._apply_body(schema_doc), format='json')
        cot.refresh_from_db()
        self.assertIsNotNone(cot.schema_document)

    def test_apply_noop_returns_200(self):
        cot = self.create_custom_object_type(name='applynoop', slug='apply-noop')
        self.create_custom_object_type_field(cot, name='stable', type='text')
        type_def = export_cot(cot)
        schema_doc = {'schema_version': '1', 'types': [type_def]}
        # First apply initialises schema_document; second apply is a true no-op.
        self.client.post(self.apply_url, data=self._apply_body(schema_doc), format='json')
        resp = self.client.post(self.apply_url, data=self._apply_body(schema_doc), format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data['applied'])
        self.assertFalse(resp.data['diffs'][0]['has_changes'])

    def test_apply_allow_destructive_string_returns_400(self):
        schema_doc = {'schema_version': '1', 'types': []}
        resp = self.client.post(
            self.apply_url,
            data={'schema': schema_doc, 'allow_destructive': 'true'},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('allow_destructive', resp.data)


# ---------------------------------------------------------------------------
# YAML request/response support
# ---------------------------------------------------------------------------


class SchemaValidationBoundsTestCase(_SchemaAPIBase):
    """Fractional minimum and maximum values survive apply, and preview then reports no change."""

    def setUp(self):
        super().setUp()
        self._grant_apply_permissions()

    def _doc(self, **field):
        field = {'id': 1, 'name': 'ratio', 'type': 'decimal', **field}
        return {'schema_version': '1', 'types': [{'name': 'bounds', 'slug': 'bounds', 'fields': [field]}]}

    def test_apply_then_preview_has_no_changes(self):
        doc = self._doc(validation_minimum=0.1, validation_maximum=400)
        resp = self.client.post(self.apply_url, data=self._apply_body(doc), format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        field = CustomObjectTypeField.objects.get(custom_object_type__slug='bounds', name='ratio')
        self.assertEqual((field.validation_minimum, field.validation_maximum), (Decimal('0.1'), Decimal('400')))

        resp = self.client.post(self.preview_url, data=doc, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertFalse(resp.data['diffs'][0]['has_changes'])

    def test_export_writes_bounds_as_numbers(self):
        doc = self._doc(validation_minimum=0.5, validation_maximum=400)
        self.client.post(self.apply_url, data=self._apply_body(doc), format='json')
        exported = export_cot(CustomObjectType.objects.get(slug='bounds'))['fields'][0]
        self.assertEqual((exported['validation_minimum'], exported['validation_maximum']), (0.5, 400))
        self.assertIs(type(exported['validation_minimum']), float)
        self.assertIs(type(exported['validation_maximum']), int)
        self.assertIn('validation_minimum: 0.5\n', yaml.safe_dump(exported))

    def test_apply_too_many_decimal_places_returns_400(self):
        resp = self.client.post(
            self.apply_url, data=self._apply_body(self._doc(validation_minimum=0.12345)), format='json'
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(CustomObjectType.objects.filter(slug='bounds').exists())

    def test_apply_fractional_bound_on_integer_array_returns_400(self):
        doc = self._doc(type='array', array_element_type='integer', validation_minimum=0.5)
        resp = self.client.post(self.apply_url, data=self._apply_body(doc), format='json')
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('whole number', resp.data['detail'])

    def test_apply_changes_existing_bound(self):
        self.client.post(self.apply_url, data=self._apply_body(self._doc(validation_minimum=0.5)), format='json')
        doc = self._doc(validation_minimum=0.1, validation_maximum=99.99)
        resp = self.client.post(self.apply_url, data=self._apply_body(doc), format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        field = CustomObjectTypeField.objects.get(custom_object_type__slug='bounds', name='ratio')
        self.assertEqual((field.validation_minimum, field.validation_maximum), (Decimal('0.1'), Decimal('99.99')))
        resp = self.client.post(self.preview_url, data=doc, format='json')
        self.assertFalse(resp.data['diffs'][0]['has_changes'])

    def test_yaml_non_finite_bound_returns_400(self):
        for field_type, bound in (('integer', '.inf'), ('decimal', '.nan')):
            with self.subTest(type=field_type, bound=bound):
                body = (
                    'schema:\n'
                    '  schema_version: "1"\n'
                    '  types:\n'
                    '    - name: bounds\n'
                    '      slug: bounds\n'
                    '      fields:\n'
                    f'        - {{id: 1, name: n, type: {field_type}, default: 1, validation_minimum: {bound}}}\n'
                )
                resp = self.client.post(self.apply_url, data=body, content_type='application/yaml')
                self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, resp.content)
                self.assertFalse(CustomObjectType.objects.filter(slug='bounds').exists())
                preview = body.replace('schema:\n', '', 1).replace('\n  ', '\n')[2:]
                resp = self.client.post(self.preview_url, data=preview, content_type='application/yaml')
                self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, resp.content)

    def test_field_api_writes_whole_bounds_as_ints(self):
        cot = self.create_custom_object_type(name='bounds', slug='bounds')
        field = self.create_custom_object_type_field(
            cot, name='cores', type='integer', validation_minimum=1, validation_maximum=128
        )
        self._grant(CustomObjectTypeField, ['view'])
        resp = self.client.get(
            reverse('plugins-api:netbox_custom_objects-api:customobjecttypefield-detail', args=[field.pk])
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = json.loads(resp.content)
        self.assertEqual((data['validation_minimum'], data['validation_maximum']), (1, 128))
        self.assertIs(type(data['validation_minimum']), int)

    def test_field_api_accepts_fractional_bound(self):
        cot = self.create_custom_object_type(name='bounds', slug='bounds')
        resp = self.client.post(
            reverse('plugins-api:netbox_custom_objects-api:customobjecttypefield-list'),
            data={'custom_object_type': cot.pk, 'name': 'ratio', 'type': 'decimal', 'validation_minimum': 6.25},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertEqual(resp.data['validation_minimum'], 6.25)


class SchemaYAMLFormatTestCase(_SchemaAPIBase):
    """POST /schema/preview/ and /schema/apply/ also accept and can return YAML."""

    def setUp(self):
        super().setUp()
        self.cot = self.create_custom_object_type(name='yamlcot', slug='yaml-cot')
        self.create_custom_object_type_field(self.cot, name='alpha', type='text')
        self._grant_apply_permissions()

    def test_preview_accepts_yaml_request_body(self):
        type_def = export_cot(self.cot)
        body = yaml.safe_dump({'schema_version': '1', 'types': [type_def]})
        resp = self.client.post(self.preview_url, data=body, content_type='application/yaml')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIn('diffs', resp.data)

    def test_preview_response_defaults_to_json_content_type(self):
        type_def = export_cot(self.cot)
        resp = self.client.post(
            self.preview_url,
            data={'schema_version': '1', 'types': [type_def]},
            format='json',
        )
        self.assertIn('application/json', resp['Content-Type'])

    def test_preview_returns_yaml_when_accepted(self):
        type_def = export_cot(self.cot)
        resp = self.client.post(
            self.preview_url,
            data={'schema_version': '1', 'types': [type_def]},
            format='json',
            headers={'accept': 'application/yaml'},
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIn('application/yaml', resp['Content-Type'])
        parsed = yaml.safe_load(resp.content)
        self.assertIn('diffs', parsed)

    def test_preview_malformed_yaml_body_returns_400(self):
        resp = self.client.post(self.preview_url, data='types: [\n', content_type='application/yaml')
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_apply_accepts_yaml_request_body_and_creates_cot(self):
        body = yaml.safe_dump(
            {
                'allow_destructive': False,
                'schema': {'schema_version': '1', 'types': [{'name': 'yamlapplied', 'slug': 'yaml-applied'}]},
            }
        )
        resp = self.client.post(self.apply_url, data=body, content_type='application/yaml')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(CustomObjectType.objects.filter(slug='yaml-applied').exists())

    def test_preview_non_dict_json_body_returns_400(self):
        resp = self.client.post(self.preview_url, data=[1, 2, 3], format='json')
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('non_field_errors', resp.data)

    def test_preview_non_dict_yaml_body_returns_400(self):
        resp = self.client.post(
            self.preview_url,
            data=yaml.safe_dump([1, 2, 3]),
            content_type='application/yaml',
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('non_field_errors', resp.data)

    def test_apply_non_dict_json_body_returns_400(self):
        resp = self.client.post(self.apply_url, data=[1, 2, 3], format='json')
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('non_field_errors', resp.data)

    def test_apply_non_dict_yaml_body_returns_400(self):
        resp = self.client.post(
            self.apply_url,
            data=yaml.safe_dump([1, 2, 3]),
            content_type='application/yaml',
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_preview_empty_yaml_body_returns_400(self):
        resp = self.client.post(self.preview_url, data='', content_type='application/yaml')
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_apply_empty_yaml_body_returns_400(self):
        resp = self.client.post(self.apply_url, data='', content_type='application/yaml')
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_apply_returns_yaml_when_accepted(self):
        body = yaml.safe_dump(
            {
                'allow_destructive': False,
                'schema': {'schema_version': '1', 'types': [{'name': 'yamlapplied2', 'slug': 'yaml-applied-2'}]},
            }
        )
        resp = self.client.post(
            self.apply_url, data=body, content_type='application/yaml', headers={'accept': 'application/yaml'}
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIn('application/yaml', resp['Content-Type'])
        parsed = yaml.safe_load(resp.content)
        self.assertTrue(parsed['applied'])


# ---------------------------------------------------------------------------
# get_models() re-entrancy
# ---------------------------------------------------------------------------


class SchemaApplyMultiCOTRecursionTestCase(_SchemaAPIBase):
    """Regression test: applying a document that creates
    multiple new, cross-referencing Custom Object Types in one request
    raised RecursionError."""

    def setUp(self):
        super().setUp()
        self._grant_apply_permissions()

    def test_apply_two_new_cross_referencing_cots_in_one_request(self):
        django_apps.clear_cache()

        # should_skip_dynamic_model_creation() disables get_models()'s
        # CustomObjectType loop under `manage.py test`; bypass it so this test
        # exercises the real vulnerable code path.
        app_config = django_apps.get_app_config('netbox_custom_objects')
        self.enterContext(mock.patch.object(nco_pkg, '_app_ready', True))
        self.enterContext(mock.patch.object(app_config, 'should_skip_dynamic_model_creation', return_value=False))

        schema_doc = {
            'schema_version': '1',
            'types': [
                {
                    'name': 'ospf_instance',
                    'slug': 'ospf-instances',
                    'fields': [
                        {'id': 1, 'name': 'name', 'type': 'text', 'primary': True, 'required': True, 'unique': True},
                    ],
                },
                {
                    'name': 'ospf_area',
                    'slug': 'ospf-areas',
                    'fields': [
                        {'id': 1, 'name': 'name', 'type': 'text', 'primary': True, 'required': True, 'unique': True},
                        {
                            'id': 2,
                            'name': 'instance',
                            'type': 'object',
                            'required': True,
                            'related_object_type': 'custom-objects/ospf-instances',
                        },
                    ],
                },
            ],
        }
        resp = self.client.post(self.apply_url, data=self._apply_body(schema_doc), format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.content)
        self.assertTrue(resp.data['applied'])
        instance_cot = CustomObjectType.objects.get(slug='ospf-instances')
        area_cot = CustomObjectType.objects.get(slug='ospf-areas')
        self.assertIn(
            instance_cot.get_model(),
            django_apps.get_models(),
            'Generated model should be returned by apps.get_models().',
        )
        self.assertIn(
            area_cot.get_model(),
            django_apps.get_models(),
            'Generated model should be returned by apps.get_models().',
        )
        self.assertFalse(nco_pkg._generating_models.get())

    def test_apply_three_new_cots_chained_references_in_one_request(self):
        """The issue notes a 3-type chain (interface -> area -> instance) fails
        identically to the 2-type case; cover it too."""
        django_apps.clear_cache()

        app_config = django_apps.get_app_config('netbox_custom_objects')
        self.enterContext(mock.patch.object(nco_pkg, '_app_ready', True))
        self.enterContext(mock.patch.object(app_config, 'should_skip_dynamic_model_creation', return_value=False))

        schema_doc = {
            'schema_version': '1',
            'types': [
                {
                    'name': 'ospf_instance',
                    'slug': 'ospf-instances',
                    'fields': [
                        {'id': 1, 'name': 'name', 'type': 'text', 'primary': True, 'required': True, 'unique': True},
                    ],
                },
                {
                    'name': 'ospf_area',
                    'slug': 'ospf-areas',
                    'fields': [
                        {'id': 1, 'name': 'name', 'type': 'text', 'primary': True, 'required': True, 'unique': True},
                        {
                            'id': 2,
                            'name': 'instance',
                            'type': 'object',
                            'required': True,
                            'related_object_type': 'custom-objects/ospf-instances',
                        },
                    ],
                },
                {
                    'name': 'ospf_interface',
                    'slug': 'ospf-interfaces',
                    'fields': [
                        {'id': 1, 'name': 'name', 'type': 'text', 'primary': True, 'required': True, 'unique': True},
                        {
                            'id': 2,
                            'name': 'area',
                            'type': 'object',
                            'required': True,
                            'related_object_type': 'custom-objects/ospf-areas',
                        },
                    ],
                },
            ],
        }
        resp = self.client.post(self.apply_url, data=self._apply_body(schema_doc), format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.content)
        self.assertTrue(resp.data['applied'])
        instance_cot = CustomObjectType.objects.get(slug='ospf-instances')
        area_cot = CustomObjectType.objects.get(slug='ospf-areas')
        interface_cot = CustomObjectType.objects.get(slug='ospf-interfaces')
        self.assertIn(
            instance_cot.get_model(),
            django_apps.get_models(),
            'Generated model should be returned by apps.get_models().',
        )
        self.assertIn(
            area_cot.get_model(),
            django_apps.get_models(),
            'Generated model should be returned by apps.get_models().',
        )
        self.assertIn(
            interface_cot.get_model(),
            django_apps.get_models(),
            'Generated model should be returned by apps.get_models().',
        )
        self.assertFalse(nco_pkg._generating_models.get())

    def test_get_models_guards_against_reentrant_cot_generation(self):
        """Deterministic counterpart to the two end-to-end tests above: whether
        those actually blow the recursion limit depends on incidental process
        state, so this simulates the re-entrant get_models() call directly and
        asserts get_model() isn't invoked twice for an already-generated COT."""
        from collections import defaultdict

        cot1 = self.create_custom_object_type(name='Reentrancy Source', slug='reentrancy-source')
        cot2 = self.create_custom_object_type(name='Reentrancy Target', slug='reentrancy-target')
        app_config = django_apps.get_app_config('netbox_custom_objects')

        call_counts = defaultdict(int)
        real_get_model = CustomObjectType.get_model
        test_case = self

        def spying_get_model(self, *args, **kwargs):
            call_counts[self.pk] += 1
            if call_counts[self.pk] > 10:
                test_case.fail(
                    f'get_model() called {call_counts[self.pk]} times for COT '
                    f'{self.pk} -- unbounded re-entrant generation'
                )
            result = real_get_model(self, *args, **kwargs)
            if call_counts[self.pk] == 1:
                # Simulate Django re-entering get_models() mid-generation.
                list(app_config.get_models())
            return result

        with (
            mock.patch.object(CustomObjectType, 'get_model', spying_get_model),
            mock.patch.object(nco_pkg, '_app_ready', True),
            mock.patch.object(app_config, 'should_skip_dynamic_model_creation', return_value=False),
        ):
            # Not calling django_apps.clear_cache() here -- it walks
            # apps.get_models() itself, which would drive this loop once
            # already before the call below even starts.
            list(app_config.get_models())

        self.assertFalse(nco_pkg._generating_models.get())
        self.assertEqual(call_counts[cot1.pk], 1)
        self.assertEqual(call_counts[cot2.pk], 1)
