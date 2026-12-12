"""
Tests for the CustomObjectTypeField model.
"""

import json
from decimal import Decimal
from unittest import mock

from django.apps import apps as django_apps
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.utils import ProgrammingError
from django.test import TestCase, tag
from django.urls import reverse
from django.utils import timezone

from core.models import ManagedFile, ObjectType
from dcim.models import Site
from extras.models import CustomFieldChoiceSet, ScriptModule
from netbox_custom_objects import models as models_module
from netbox_custom_objects.api.serializers import get_serializer_class
from netbox_custom_objects.constants import APP_LABEL
from netbox_custom_objects.field_types import FIELD_TYPE_CLASS, PolymorphicObjectReverseDescriptor
from netbox_custom_objects.models import (
    CustomObjectType,
    CustomObjectTypeField,
    _reverse_accessors,
    model_in_generation,
)
from netbox_custom_objects.tables import CustomObjectTypeFieldTable

from ..base import CustomObjectsTestCase


class CustomObjectTypeFieldTestCase(CustomObjectsTestCase, TestCase):
    """Test cases for CustomObjectTypeField model."""

    def setUp(self):
        """Set up test data."""
        super().setUp()
        self.custom_object_type = self.create_custom_object_type(name='TestObject')

    def test_custom_object_type_field_creation(self):
        """Test creating a CustomObjectTypeField."""
        field = self.create_custom_object_type_field(
            self.custom_object_type,
            name='test_field',
            label='Test Field',
            type='text',
            description='A test field',
            required=True,
            unique=True,
        )

        self.assertEqual(field.name, 'test_field')
        self.assertEqual(field.label, 'Test Field')
        self.assertEqual(field.type, 'text')
        self.assertEqual(field.description, 'A test field')
        self.assertTrue(field.required)
        self.assertTrue(field.unique)
        self.assertEqual(str(field), 'Test Field')

    def test_custom_object_type_field_name_validation(self):
        """Test field name validation."""
        invalid_names = [
            'test-field',  # hyphen not allowed
            'test__field',  # double underscore not allowed
            '_test_field',  # leading underscore not allowed
            'test_field_',  # trailing underscore not allowed
        ]
        for invalid_name in invalid_names:
            with self.assertRaises(ValidationError, msg=f'Expected ValidationError for name={invalid_name!r}'):
                field = CustomObjectTypeField(
                    custom_object_type=self.custom_object_type,
                    name=invalid_name,
                    type='text',
                )
                field.full_clean()

    def test_custom_object_type_field_reserved_name_rejected(self):
        """Field names in RESERVED_FIELD_NAMES must be rejected with ValidationError."""
        reserved_names = (
            'owner',
            'tags',
            'id',
            'created',
            'last_updated',
            'local_context_data',
            'limit',
            'search',
            'start',
            'changelog',
            'class_type',
            'display',
            'url',
            'add_tags',
            'changelog_message',
            'empty_values',
            'get_config_context',
            'get_queryset',
            'get_url',
            'is_type_of',
            'remove_tags',
        )
        for reserved in reserved_names:
            with self.assertRaisesMessage(ValidationError, f'Field name "{reserved}" is reserved'):
                field = CustomObjectTypeField(
                    custom_object_type=self.custom_object_type,
                    name=reserved,
                    type='text',
                )
                field.full_clean()

    def test_rename_to_reserved_name_rejected(self):
        field = self.create_custom_object_type_field(self.custom_object_type, name='quota', type='integer')
        field = CustomObjectTypeField.objects.get(pk=field.pk)
        field.name = 'limit'
        with self.assertRaisesMessage(ValidationError, 'Field name "limit" is reserved'):
            field.full_clean()

    def test_existing_field_with_reserved_name_can_be_changed(self):
        # e.g. created before the name was reserved
        field = self.create_custom_object_type_field(self.custom_object_type, name='limit', type='integer')
        field = CustomObjectTypeField.objects.get(pk=field.pk)
        field.label = 'Quota'
        field.full_clean()

    def test_from_db_populates_original_snapshot(self):
        """
        Loading a field from the database (e.g. via a plain queryset fetch) must
        succeed and populate .original from the row's own values -- this is what
        save() diffs against to detect renames/type changes. Also guards
        from_db()'s signature against Django versions that call it with extra
        keyword arguments (e.g. Django 6.1's fetch_mode).
        """
        created = self.create_custom_object_type_field(
            self.custom_object_type,
            name='test_field',
            label='Test Field',
            type='text',
        )

        fetched = CustomObjectTypeField.objects.get(pk=created.pk)

        self.assertEqual(fetched.original.name, 'test_field')
        self.assertEqual(fetched.original.label, 'Test Field')

    def test_required_toggle_rejected_when_existing_row_is_blank(self):
        """Toggling optional -> required must be rejected if an existing row is blank.

        Otherwise full_clean() (form submission, API PATCH, branch merge) would
        reject that row on its very next save, even for an edit unrelated to
        this field. Mirrors the analogous non-unique-values pre-flight check.
        """
        field = self.create_custom_object_type_field(
            self.custom_object_type,
            name='note',
            type='text',
            required=False,
        )
        model = self.custom_object_type.get_model()
        model.objects.create()

        field = CustomObjectTypeField.objects.get(pk=field.pk)
        field.required = True
        with self.assertRaises(ValidationError):
            field.full_clean()

    def test_required_toggle_allowed_when_no_blank_rows(self):
        """Toggling optional -> required succeeds when no existing row is blank."""
        field = self.create_custom_object_type_field(
            self.custom_object_type,
            name='note',
            type='text',
            required=False,
        )
        model = self.custom_object_type.get_model()
        model.objects.create(note='has a value')

        field = CustomObjectTypeField.objects.get(pk=field.pk)
        field.required = True
        field.full_clean()  # must not raise

    def test_required_toggle_rejected_for_coordinates_with_one_half_blank(self):
        """A coordinates field's latitude/longitude halves are checked independently."""
        field = self.create_custom_object_type_field(
            self.custom_object_type,
            name='geo',
            type='coordinates',
            required=False,
        )
        model = self.custom_object_type.get_model()
        model.objects.create(geo_latitude=10, geo_longitude=None)

        field = CustomObjectTypeField.objects.get(pk=field.pk)
        field.required = True
        with self.assertRaises(ValidationError):
            field.full_clean()

    def test_required_toggle_does_not_crash_for_polymorphic_relationship_fields(self):
        """Polymorphic object/multiobject fields must not crash on toggle.

        Their model field(s) are not a real, directly queryable Django Field at all
        (a polymorphic object field's GenericForeignKey entry; a polymorphic
        multiobject field's PolymorphicM2MDescriptor, which has no .blank attribute)
        -- neither is checked by the required-toggle pre-flight check, but they must
        be skipped cleanly rather than raising AttributeError/FieldError. Plain
        object/multiobject fields, by contrast, ARE checked (see
        test_required_toggle_rejected_when_existing_object_row_is_blank et al).
        """
        device_ot = self.get_device_object_type()
        site_ot = self.get_site_object_type()

        poly_object = self.create_polymorphic_field(
            self.custom_object_type,
            related_object_types=[device_ot, site_ot],
            name='poly_dev',
            type='object',
            required=False,
        )
        poly_multiobject = self.create_polymorphic_field(
            self.custom_object_type,
            related_object_types=[device_ot, site_ot],
            name='poly_devs',
            type='multiobject',
            required=False,
        )

        for field in (poly_object, poly_multiobject):
            with self.subTest(field=field.name):
                field = CustomObjectTypeField.objects.get(pk=field.pk)
                field.required = True
                field.full_clean()  # must not raise

    def test_required_toggle_rejected_when_existing_object_row_is_blank(self):
        """A plain object field's FK is checked by the required-toggle
        pre-flight check, same as every scalar type."""
        site_ot = self.get_site_object_type()
        field = self.create_custom_object_type_field(
            self.custom_object_type,
            name='site',
            type='object',
            related_object_type=site_ot,
            required=False,
        )
        model = self.custom_object_type.get_model()
        model.objects.create()

        field = CustomObjectTypeField.objects.get(pk=field.pk)
        field.required = True
        with self.assertRaises(ValidationError):
            field.full_clean()

    def test_required_toggle_allowed_when_no_blank_object_rows(self):
        """Toggling a plain object field to required succeeds when every existing
        row already has a value."""
        site_ot = self.get_site_object_type()
        site = Site.objects.create(name='Req Toggle Site', slug='req-toggle-site')
        field = self.create_custom_object_type_field(
            self.custom_object_type,
            name='site',
            type='object',
            related_object_type=site_ot,
            required=False,
        )
        model = self.custom_object_type.get_model()
        model.objects.create(site=site)

        field = CustomObjectTypeField.objects.get(pk=field.pk)
        field.required = True
        field.full_clean()  # must not raise

    def test_required_toggle_rejected_when_existing_multiobject_row_is_blank(self):
        """A plain multiobject field's M2M is also checked by the required-toggle
        pre-flight check: even though full_clean() can never validate an M2M
        field, the pre-flight check queries existing data directly via
        values_list(), which still correctly catches a blank row."""
        site_ot = self.get_site_object_type()
        field = self.create_custom_object_type_field(
            self.custom_object_type,
            name='sites',
            type='multiobject',
            related_object_type=site_ot,
            required=False,
        )
        model = self.custom_object_type.get_model()
        model.objects.create()

        field = CustomObjectTypeField.objects.get(pk=field.pk)
        field.required = True
        with self.assertRaises(ValidationError):
            field.full_clean()

    def test_required_toggle_rejected_when_one_of_several_multiobject_rows_is_blank(self):
        """The pre-flight check's values_list() query must use a LEFT OUTER JOIN,
        not an INNER JOIN, across the M2M -- otherwise a blank row would be
        silently excluded from the result rather than surfaced as (None,), and a
        blank row sitting alongside filled ones would slip through undetected."""
        site_ot = self.get_site_object_type()
        site = Site.objects.create(name='Req Toggle Site Mixed', slug='req-toggle-site-mixed')
        field = self.create_custom_object_type_field(
            self.custom_object_type,
            name='sites',
            type='multiobject',
            related_object_type=site_ot,
            required=False,
        )
        model = self.custom_object_type.get_model()
        filled = model.objects.create()
        getattr(filled, 'sites').set([site])
        model.objects.create()  # blank, alongside the filled row above

        field = CustomObjectTypeField.objects.get(pk=field.pk)
        field.required = True
        with self.assertRaises(ValidationError):
            field.full_clean()

    def test_required_toggle_allowed_when_no_blank_multiobject_rows(self):
        """Toggling a plain multiobject field to required succeeds when every
        existing row already has at least one related object."""
        site_ot = self.get_site_object_type()
        site = Site.objects.create(name='Req Toggle Site M2M', slug='req-toggle-site-m2m')
        field = self.create_custom_object_type_field(
            self.custom_object_type,
            name='sites',
            type='multiobject',
            related_object_type=site_ot,
            required=False,
        )
        model = self.custom_object_type.get_model()
        instance = model.objects.create()
        getattr(instance, 'sites').set([site])

        field = CustomObjectTypeField.objects.get(pk=field.pk)
        field.required = True
        field.full_clean()  # must not raise

    def test_custom_object_type_field_unique_name_per_type(self):
        """Test that field names must be unique within a custom object type."""
        self.create_custom_object_type_field(self.custom_object_type, name='test_field', type='text')

        # Should not allow duplicate field name within the same type
        with self.assertRaises(Exception):
            self.create_custom_object_type_field(self.custom_object_type, name='test_field', type='integer')

    def test_schema_id_skips_ids_in_use_when_counter_lags(self):
        """Allocating a field ID also advances a stale counter."""
        self.create_custom_object_type_field(self.custom_object_type, name='a', type='text')
        self.create_custom_object_type_field(self.custom_object_type, name='b', type='text')
        CustomObjectType.objects.filter(pk=self.custom_object_type.pk).update(next_schema_id=1)

        field = self.create_custom_object_type_field(self.custom_object_type, name='c', type='text')

        self.assertEqual(field.schema_id, 3)
        self.custom_object_type.refresh_from_db()
        self.assertEqual(self.custom_object_type.next_schema_id, 3)

    def test_schema_id_not_reused_after_field_delete(self):
        self.create_custom_object_type_field(self.custom_object_type, name='a', type='text')
        self.create_custom_object_type_field(self.custom_object_type, name='b', type='text').delete()

        field = self.create_custom_object_type_field(self.custom_object_type, name='c', type='text')

        self.assertEqual(field.schema_id, 3)

    def test_custom_object_type_field_validation_regex_text_only(self):
        """Test that regex validation can only be set on text fields."""
        # Should work for text field
        field = CustomObjectTypeField(
            custom_object_type=self.custom_object_type, name='test_field', type='text', validation_regex='^[A-Z]+$'
        )
        field.full_clean()

        # Should fail for integer field
        with self.assertRaises(ValidationError):
            field = CustomObjectTypeField(
                custom_object_type=self.custom_object_type,
                name='test_field2',
                type='integer',
                validation_regex='^[A-Z]+$',
            )
            field.full_clean()

    def test_custom_object_type_field_default_matches_regex_like_objects(self):
        """
        A default is checked against validation_regex with the same search semantics
        RegexValidator applies to object values, so an unanchored regex that accepts an
        object value also accepts it as the field's default.
        """
        field = CustomObjectTypeField(
            custom_object_type=self.custom_object_type,
            name='site',
            type='url',
            validation_regex=r'example\.com',
            default='https://example.com',
        )
        field.full_clean()

        field.default = 'https://example.org'
        with self.assertRaises(ValidationError) as cm:
            field.full_clean()
        self.assertIn('default', cm.exception.error_dict)

    def test_custom_object_type_field_boolean_unique_validation(self):
        """Test that boolean fields cannot be unique."""
        with self.assertRaises(ValidationError):
            field = CustomObjectTypeField(
                custom_object_type=self.custom_object_type, name='test_field', type='boolean', unique=True
            )
            field.full_clean()

    def test_custom_object_type_field_choice_set_validation(self):
        """Test choice set validation for select fields."""
        choice_set = self.create_choice_set()

        # Should require choice set for select field
        with self.assertRaises(ValidationError):
            field = CustomObjectTypeField(custom_object_type=self.custom_object_type, name='test_field', type='select')
            field.full_clean()

        # Should not allow choice set for non-select field
        with self.assertRaises(ValidationError):
            field = CustomObjectTypeField(
                custom_object_type=self.custom_object_type, name='test_field', type='text', choice_set=choice_set
            )
            field.full_clean()

    def test_custom_object_type_field_object_type_validation(self):
        """Test object type validation for object/multiobject fields."""
        # Should require related_object_type for object field
        with self.assertRaises(ValidationError):
            field = CustomObjectTypeField(custom_object_type=self.custom_object_type, name='test_field', type='object')
            field.full_clean()

        # Should not allow related_object_type for non-object field
        device_ct = self.get_device_object_type()
        with self.assertRaises(ValidationError):
            field = CustomObjectTypeField(
                custom_object_type=self.custom_object_type,
                name='test_field',
                type='text',
                related_object_type=device_ct,
            )
            field.full_clean()

    def test_related_object_filter_validation(self):
        site_ot = ObjectType.objects.get_for_model(Site)

        valid_filters = (
            {'status': 'active'},
            {'status': ['active', 'planned']},
            {'id': 1, 'is_active': True, 'tenant': None, 'region_id': '$region'},
            {'vid': [1, 2.5, False, None]},
        )
        for related_object_filter in valid_filters:
            with self.subTest(related_object_filter=related_object_filter):
                CustomObjectTypeField(
                    custom_object_type=self.custom_object_type,
                    name='test_field',
                    type='object',
                    related_object_type=site_ot,
                    related_object_filter=related_object_filter,
                ).full_clean()

        # Nested dicts and lists can't be rendered as query parameters
        invalid_filters = (
            {'and': [{'attr': 'status', 'value': 'active'}, {'attr': 'name', 'value': 'test'}]},
            {'status': {'value': 'active'}},
            {'status': [['active']]},
            {'status': ('active', ['planned'])},
            {'status': ['active', ('planned',)]},
        )
        for related_object_filter in invalid_filters:
            with self.subTest(related_object_filter=related_object_filter):
                with self.assertRaises(ValidationError) as cm:
                    CustomObjectTypeField(
                        custom_object_type=self.custom_object_type,
                        name='test_field',
                        type='multiobject',
                        related_object_type=site_ot,
                        related_object_filter=related_object_filter,
                    ).full_clean()
                self.assertIn('related_object_filter', cm.exception.message_dict)

    def test_custom_object_type_field_get_absolute_url(self):
        """
        Test get_absolute_url method.
        Note: get_absolute_url for CustomObjectTypeField returns the absolute_url of the COT, because fields
        are not exposed individually in the UI or API.
        """
        field = self.create_custom_object_type_field(self.custom_object_type, name='test_field', type='text')
        expected_url = reverse('plugins:netbox_custom_objects:customobjecttype', args=[field.custom_object_type.pk])
        self.assertEqual(field.get_absolute_url(), expected_url)

    def test_custom_object_type_field_validation_methods(self):
        """Test field validation methods."""
        field = self.create_custom_object_type_field(
            self.custom_object_type, name='test_field', type='integer', validation_minimum=0, validation_maximum=100
        )

        # Test valid value
        field.validate(50)

        # Test value below minimum
        with self.assertRaises(ValidationError):
            field.validate(-1)

        # Test value above maximum
        with self.assertRaises(ValidationError):
            field.validate(101)

    def test_custom_object_type_field_serialization(self):
        """Test field serialization and deserialization."""
        field = self.create_custom_object_type_field(self.custom_object_type, name='test_field', type='text')

        test_value = 'test value'
        serialized = field.serialize(test_value)
        deserialized = field.deserialize(serialized)

        self.assertEqual(deserialized, test_value)


class PrimaryFieldTestCase(CustomObjectsTestCase, TestCase):
    """Saving a field as primary demotes the type's other primary field."""

    def setUp(self):
        super().setUp()
        self.cot = self.create_custom_object_type(name='zone', slug='zones')
        self.name = self.create_custom_object_type_field(self.cot, name='name', type='text', primary=True)
        self.code = self.create_custom_object_type_field(self.cot, name='code', type='text')

    def _primaries(self):
        return list(self.cot.fields.filter(primary=True).values_list('name', flat=True))

    def test_new_primary_field_demotes_the_old_one(self):
        self.create_custom_object_type_field(self.cot, name='title', type='text', primary=True)
        self.assertEqual(self._primaries(), ['title'])

    def test_existing_field_made_primary_demotes_the_old_one(self):
        code = CustomObjectTypeField.objects.get(pk=self.code.pk)
        code.primary = True
        code.save()
        self.assertEqual(self._primaries(), ['code'])
        obj = self.cot.get_model().objects.create(name='Zone A', code='ZA')
        self.assertEqual(str(obj), 'ZA')

    def test_type_instance_stays_current(self):
        # The demoted field's save bumps the caller's type instance, so its model isn't rebuilt.
        code = CustomObjectTypeField.objects.get(pk=self.code.pk)
        code.primary = True
        code.save()
        stored = CustomObjectType.objects.get(pk=self.cot.pk).cache_timestamp
        self.assertEqual(code.custom_object_type.cache_timestamp, stored)

    def test_saving_the_primary_field_keeps_it_primary(self):
        name = CustomObjectTypeField.objects.get(pk=self.name.pk)
        name.label = 'Zone name'
        name.save()
        self.assertEqual(self._primaries(), ['name'])

    def test_field_demoted_since_it_was_loaded_stays_demoted(self):
        name = CustomObjectTypeField.objects.get(pk=self.name.pk)
        code = CustomObjectTypeField.objects.get(pk=self.code.pk)
        code.primary = True
        code.save()
        # Saving the copy loaded before the promotion doesn't undo it.
        name.label = 'Zone name'
        name.save()
        self.assertEqual(self._primaries(), ['code'])

    def test_save_without_primary_in_update_fields_demotes_nothing(self):
        code = CustomObjectTypeField.objects.get(pk=self.code.pk)
        code.primary = True
        code.label = 'Code'
        code.save(update_fields=['label'])
        self.assertEqual(self._primaries(), ['name'])

    def test_other_types_keep_their_primary_field(self):
        other = self.create_custom_object_type(name='rack', slug='racks')
        self.create_custom_object_type_field(other, name='name', type='text', primary=True)
        self.create_custom_object_type_field(self.cot, name='title', type='text', primary=True)
        self.assertEqual(list(other.fields.filter(primary=True).values_list('name', flat=True)), ['name'])


class RelatedNameTestCase(CustomObjectsTestCase, TestCase):
    """Tests for the related_name field on Object and MultiObject fields."""

    def setUp(self):
        super().setUp()
        # "SLB" is the target (reverse side); "Certificate" holds the forward relation.
        self.slb_cot = self.create_custom_object_type(name='SLB', slug='slb')
        self.create_custom_object_type_field(self.slb_cot, name='name', label='Name', type='text', primary=True)
        self.slb_object_type = ObjectType.objects.get(
            app_label='netbox_custom_objects',
            model=self.slb_cot.get_table_model_name(self.slb_cot.id).lower(),
        )

        self.cert_cot = self.create_custom_object_type(name='Certificate', slug='certificate')
        self.create_custom_object_type_field(self.cert_cot, name='name', label='Name', type='text', primary=True)

    # ------------------------------------------------------------------ #
    # Validation                                                           #
    # ------------------------------------------------------------------ #

    def test_related_name_rejected_on_non_object_field(self):
        """related_name cannot be set on non-object field types."""
        for field_type in ('text', 'integer', 'boolean', 'date'):
            with self.subTest(field_type=field_type):
                field = CustomObjectTypeField(
                    custom_object_type=self.cert_cot,
                    name='some_field',
                    type=field_type,
                    related_name='my_reverse',
                )
                with self.assertRaises(ValidationError) as cm:
                    field.full_clean()
                self.assertIn('related_name', cm.exception.message_dict)

    def test_related_name_invalid_characters_rejected(self):
        """related_name must contain only lowercase alphanumeric characters and underscores."""
        for bad_value in ('My-Name', 'has space', 'UPPER', 'has--double', 'has__double'):
            with self.subTest(value=bad_value):
                field = CustomObjectTypeField(
                    custom_object_type=self.cert_cot,
                    name='slb',
                    type='object',
                    related_object_type=self.slb_object_type,
                    related_name=bad_value,
                )
                with self.assertRaises(ValidationError):
                    field.full_clean()

    def test_duplicate_related_name_same_target_rejected(self):
        """Two fields with the same related_name pointing at the same related_object_type raise ValidationError."""
        self.create_custom_object_type_field(
            self.cert_cot,
            name='slb',
            type='object',
            related_object_type=self.slb_object_type,
            related_name='certificates',
        )
        field = CustomObjectTypeField(
            custom_object_type=self.cert_cot,
            name='slb2',
            type='object',
            related_object_type=self.slb_object_type,
            related_name='certificates',
        )
        with self.assertRaises(ValidationError) as cm:
            field.full_clean()
        self.assertIn('related_name', cm.exception.message_dict)

    def test_same_related_name_different_targets_allowed(self):
        """The same related_name is allowed when the related_object_type differs."""
        site_ct = self.get_site_object_type()
        self.create_custom_object_type_field(
            self.cert_cot,
            name='slb',
            type='object',
            related_object_type=self.slb_object_type,
            related_name='certificates',
        )
        # Same related_name but targeting a different model — should not raise.
        field = CustomObjectTypeField(
            custom_object_type=self.cert_cot,
            name='site',
            type='object',
            related_object_type=site_ct,
            related_name='certificates',
        )
        field.full_clean()  # Should not raise.

    def test_blank_related_name_allows_multiple_fields_same_target(self):
        """Multiple fields with no related_name targeting the same object type are allowed."""
        self.create_custom_object_type_field(
            self.cert_cot,
            name='slb',
            type='object',
            related_object_type=self.slb_object_type,
        )
        field = CustomObjectTypeField(
            custom_object_type=self.cert_cot,
            name='slb2',
            type='object',
            related_object_type=self.slb_object_type,
        )
        field.full_clean()  # blank related_name is excluded from the uniqueness constraint.

    @tag('regression')
    def test_related_name_colliding_with_target_model_attribute_rejected(self):
        """related_name must not overwrite an existing attribute on a core target model."""
        site_ct = self.get_site_object_type()
        original_save = Site.save
        # A method, a concrete field, and a core NetBox reverse accessor.
        for field_type in ('object', 'multiobject'):
            for name in ('save', 'slug', 'devices'):
                with self.subTest(field_type=field_type, related_name=name):
                    field = CustomObjectTypeField(
                        custom_object_type=self.cert_cot,
                        name='site',
                        type=field_type,
                        related_object_type=site_ct,
                        related_name=name,
                    )
                    with self.assertRaises(ValidationError) as cm:
                        field.full_clean()
                    self.assertIn('related_name', cm.exception.message_dict)
        self.assertIs(Site.save, original_save)

    @tag('regression')
    def test_related_name_colliding_with_static_plugin_reverse_accessor_rejected(self):
        """Reverse accessors from the plugin's own static models share APP_LABEL but must not be overwritten."""
        choice_set_ot = ObjectType.objects.get_for_model(CustomFieldChoiceSet)
        original = CustomFieldChoiceSet.choices_for_object_type
        for field_type in ('object', 'multiobject'):
            with self.subTest(field_type=field_type):
                field = CustomObjectTypeField(
                    custom_object_type=self.cert_cot,
                    name='choice_set_ref',
                    type=field_type,
                    related_object_type=choice_set_ot,
                    related_name='choices_for_object_type',
                )
                with self.assertRaises(ValidationError) as cm:
                    field.full_clean()
                self.assertIn('related_name', cm.exception.message_dict)
        self.assertIs(CustomFieldChoiceSet.choices_for_object_type, original)

    @tag('regression')
    def test_polymorphic_related_name_rejects_stale_non_polymorphic_accessor(self):
        """A polymorphic field must not claim a name held by a stale non-polymorphic accessor.

        The polymorphic wiring paths refuse to replace a non-polymorphic accessor, so accepting
        the name would save the field without ever installing its reverse descriptor.
        """
        site_ct = self.get_site_object_type()
        name = 'stale_certificates'
        self.addCleanup(lambda: name in Site.__dict__ and delattr(Site, name))

        # Leave a stale FK reverse accessor on Site, as a worker that hasn't regenerated the
        # type's model since the field was deleted still has it.
        np_field = self.create_custom_object_type_field(
            self.cert_cot,
            name='site',
            type='object',
            related_object_type=site_ct,
            related_name=name,
        )
        self.cert_cot.refresh_from_db()
        self.cert_cot.get_model()
        stale = Site.__dict__[name]
        np_field.delete()
        setattr(Site, name, stale)

        poly_field = self.create_custom_object_type_field(
            self.cert_cot,
            name='assigned_to',
            type='object',
            is_polymorphic=True,
        )
        poly_field.related_object_types.set([site_ct])
        poly_field = CustomObjectTypeField.objects.get(pk=poly_field.pk)
        poly_field.related_name = name
        with self.assertRaises(ValidationError) as cm:
            poly_field.full_clean()
        self.assertIn('related_name', cm.exception.message_dict)

    @tag('regression')
    def test_related_name_collision_rejected_when_making_existing_field_unique(self):
        """The clobber guard must run before the uniqueness probe installs the reverse accessor."""
        site_ct = self.get_site_object_type()
        original_save = Site.save
        # Restore Site.save even if the guard regresses, so the clobber doesn't leak into other tests.
        self.addCleanup(setattr, Site, 'save', original_save)
        created = self.create_custom_object_type_field(
            self.cert_cot,
            name='site',
            type='object',
            related_object_type=site_ct,
        )
        # Load from the DB so _original is populated and the unique=False -> True probe runs.
        field = CustomObjectTypeField.objects.get(pk=created.pk)
        field.unique = True
        field.related_name = 'save'
        with self.assertRaises(ValidationError) as cm:
            field.full_clean()
        self.assertIn('related_name', cm.exception.message_dict)
        self.assertIs(Site.save, original_save)

    @tag('regression')
    def test_related_name_colliding_with_custom_object_target_field_rejected(self):
        """related_name must not overwrite a field on a custom object target model."""
        self.slb_cot.get_model()
        for field_type in ('object', 'multiobject'):
            with self.subTest(field_type=field_type):
                field = CustomObjectTypeField(
                    custom_object_type=self.cert_cot,
                    name='slb',
                    type=field_type,
                    related_object_type=self.slb_object_type,
                    related_name='name',
                )
                with self.assertRaises(ValidationError) as cm:
                    field.full_clean()
                self.assertIn('related_name', cm.exception.message_dict)

    def test_self_referential_related_name_matching_field_name_rejected(self):
        """A field to its own type can't use its own name as related_name."""
        for field_type in ('object', 'multiobject'):
            with self.subTest(field_type=field_type):
                field = CustomObjectTypeField(
                    custom_object_type=self.slb_cot,
                    name='peers',
                    type=field_type,
                    related_object_type=self.slb_object_type,
                    related_name='peers',
                )
                with self.assertRaises(ValidationError) as cm:
                    field.full_clean()
                self.assertIn('related_name', cm.exception.message_dict)

    def test_field_name_matching_reverse_accessor_rejected(self):
        """A field can't take the related_name of a field pointing at its type, as a new or a renamed field."""
        self.create_custom_object_type_field(
            self.cert_cot,
            name='slbs',
            type='multiobject',
            related_object_type=self.slb_object_type,
            related_name='certificates',
        )
        self.create_custom_object_type_field(
            self.slb_cot,
            name='backups',
            type='multiobject',
            related_object_type=self.slb_object_type,
            related_name='primaries',
        )
        notes = self.create_custom_object_type_field(self.slb_cot, name='notes', type='text')

        for name in ('certificates', 'primaries'):
            with self.subTest(name=name):
                field = CustomObjectTypeField(custom_object_type=self.slb_cot, name=name, type='text')
                with self.assertRaises(ValidationError) as cm:
                    field.full_clean()
                self.assertIn('name', cm.exception.message_dict)

                notes = CustomObjectTypeField.objects.get(pk=notes.pk)
                notes.name = name
                with self.assertRaises(ValidationError) as cm:
                    notes.full_clean()
                self.assertIn('name', cm.exception.message_dict)

        # The same name on another type is fine.
        CustomObjectTypeField(custom_object_type=self.cert_cot, name='primaries', type='text').full_clean()

    @tag('regression')
    def test_existing_field_owning_reverse_accessor_revalidates(self):
        """Re-cleaning a field whose own reverse accessor is already installed must succeed."""
        for field_type, name in (('object', 'certificates'), ('multiobject', 'certificate_set')):
            with self.subTest(field_type=field_type):
                field = self.create_custom_object_type_field(
                    self.cert_cot,
                    name=f'slb_{field_type}',
                    type=field_type,
                    related_object_type=self.slb_object_type,
                    related_name=name,
                )
                self.cert_cot.refresh_from_db()
                self.cert_cot.get_model()
                self.assertTrue(hasattr(self.slb_object_type.model_class(), name))
                field.refresh_from_db()
                field.full_clean()  # Should not raise.

    # ------------------------------------------------------------------ #
    # Object (FK) reverse accessor                                        #
    # ------------------------------------------------------------------ #

    def test_object_field_with_related_name_creates_reverse_accessor(self):
        """A named reverse accessor is available on the related model after an Object field is saved."""
        self.create_custom_object_type_field(
            self.cert_cot,
            name='slb',
            type='object',
            related_object_type=self.slb_object_type,
            related_name='certificates',
        )
        # Generate Certificate's model so it contributes the FK (and its reverse) to SLB's class.
        # Refresh slb_cot so its Python-side cache_timestamp matches the DB value bumped by the
        # signal (creating a TYPE_OBJECT field bumps the related COT's cache_timestamp).
        self.cert_cot.get_model()
        self.slb_cot.refresh_from_db()
        slb_model = self.slb_cot.get_model()
        self.assertTrue(
            hasattr(slb_model, 'certificates'),
            "Expected reverse accessor 'certificates' on SLB model.",
        )

    def test_object_field_reverse_accessor_returns_correct_objects(self):
        """The reverse FK manager returns only the Certificate instances that reference a given SLB."""
        self.create_custom_object_type_field(
            self.cert_cot,
            name='slb',
            type='object',
            related_object_type=self.slb_object_type,
            related_name='certificates',
        )
        cert_model = self.cert_cot.get_model()
        self.slb_cot.refresh_from_db()
        slb_model = self.slb_cot.get_model()

        slb_a = slb_model.objects.create(name='SLB-A')
        slb_b = slb_model.objects.create(name='SLB-B')
        cert_1 = cert_model.objects.create(name='Cert-1', slb=slb_a)
        cert_2 = cert_model.objects.create(name='Cert-2', slb=slb_a)
        cert_model.objects.create(name='Cert-3', slb=slb_b)

        result = list(slb_a.certificates.all())
        self.assertIn(cert_1, result)
        self.assertIn(cert_2, result)
        self.assertEqual(len(result), 2)
        self.assertEqual(slb_b.certificates.count(), 1)

    def test_object_field_without_related_name_uses_auto_generated_name(self):
        """Without related_name, the auto-generated accessor follows the {table}_{field}_set convention."""
        self.create_custom_object_type_field(
            self.cert_cot,
            name='slb',
            type='object',
            related_object_type=self.slb_object_type,
        )
        self.cert_cot.get_model()
        self.slb_cot.refresh_from_db()
        slb_model = self.slb_cot.get_model()

        table_model_name = self.cert_cot.get_table_model_name(self.cert_cot.id).lower()
        expected_accessor = f'{table_model_name}_slb_set'
        self.assertTrue(
            hasattr(slb_model, expected_accessor),
            f"Expected auto-generated reverse accessor '{expected_accessor}' on SLB model.",
        )

    # ------------------------------------------------------------------ #
    # MultiObject (M2M) reverse accessor                                  #
    # ------------------------------------------------------------------ #

    def test_multiobject_field_with_related_name_creates_reverse_manager(self):
        """A named reverse manager is available on the related model after a MultiObject field is saved."""
        self.create_custom_object_type_field(
            self.cert_cot,
            name='slbs',
            type='multiobject',
            related_object_type=self.slb_object_type,
            related_name='certificates',
        )
        self.cert_cot.get_model()
        slb_model = self.slb_cot.get_model()
        self.assertTrue(
            hasattr(slb_model, 'certificates'),
            "Expected reverse manager 'certificates' on SLB model.",
        )

    def test_multiobject_field_reverse_manager_returns_correct_objects(self):
        """The reverse M2M manager returns only the Certificate instances linked to a given SLB."""
        self.create_custom_object_type_field(
            self.cert_cot,
            name='slbs',
            type='multiobject',
            related_object_type=self.slb_object_type,
            related_name='certificates',
        )
        cert_model = self.cert_cot.get_model()
        slb_model = self.slb_cot.get_model()

        slb_a = slb_model.objects.create(name='SLB-A')
        slb_b = slb_model.objects.create(name='SLB-B')
        cert_1 = cert_model.objects.create(name='Cert-1')
        cert_2 = cert_model.objects.create(name='Cert-2')
        cert_1.slbs.add(slb_a)
        cert_2.slbs.add(slb_a, slb_b)

        result = list(slb_a.certificates.all())
        self.assertIn(cert_1, result)
        self.assertIn(cert_2, result)
        self.assertEqual(len(result), 2)
        self.assertEqual(slb_b.certificates.count(), 1)
        self.assertIn(cert_2, slb_b.certificates.all())

    def test_self_referential_multiobject_field_reverse_manager_returns_correct_objects(self):
        """A MultiObject field to its own type keeps its related_name and links in one direction only."""
        self.create_custom_object_type_field(
            self.slb_cot,
            name='backups',
            type='multiobject',
            related_object_type=self.slb_object_type,
            related_name='primaries',
        )
        slb_model = self.slb_cot.get_model()
        field = slb_model._meta.get_field('backups')
        self.assertFalse(field.remote_field.symmetrical)
        self.assertEqual(field.remote_field.related_name, 'primaries')
        self.assertIs(field.remote_field.through._meta.get_field('target').related_model, slb_model)

        primary = slb_model.objects.create(name='SLB-A')
        backup = slb_model.objects.create(name='SLB-B')
        primary.backups.add(backup)

        self.assertEqual(list(primary.backups.all()), [backup])
        self.assertEqual(list(backup.backups.all()), [])
        self.assertEqual(list(backup.primaries.all()), [primary])
        self.assertEqual(list(primary.primaries.all()), [])
        self.assertEqual(list(slb_model.objects.filter(primaries=primary)), [backup])

        # The class rebuilt after another field change has it too.
        self.create_custom_object_type_field(self.slb_cot, name='notes', type='text')
        slb_model = self.slb_cot.get_model()
        backup = slb_model.objects.get(pk=backup.pk)
        self.assertEqual(list(backup.primaries.values_list('pk', flat=True)), [primary.pk])

    def _rebuild_after_renaming_another_field(self, notes):
        """Rename *notes*, then rebuild while the previous class is still cached, as the rename does."""
        notes = CustomObjectTypeField.objects.get(pk=notes.pk)
        notes.name = f'{notes.name}_renamed'
        notes.save()
        return CustomObjectType.objects.get(pk=self.slb_cot.pk).get_model(no_cache=True)

    def test_self_referential_object_reverse_accessor_after_model_regeneration(self):
        """The reverse accessor of an Object field to its own type is the rebuilt class's."""
        self.create_custom_object_type_field(
            self.slb_cot,
            name='backup',
            type='object',
            related_object_type=self.slb_object_type,
            related_name='primary_of',
        )
        notes = self.create_custom_object_type_field(self.slb_cot, name='notes', type='text')
        slb_model = self.slb_cot.get_model()
        backup = slb_model.objects.create(name='SLB-B')
        primary = slb_model.objects.create(name='SLB-A', backup=backup)

        slb_model = self._rebuild_after_renaming_another_field(notes)
        primaries = slb_model.objects.get(pk=backup.pk).primary_of.all()
        self.assertIs(primaries.model, slb_model)
        self.assertEqual([p.pk for p in primaries], [primary.pk])

    def test_self_referential_multiobject_reverse_accessor_after_model_regeneration(self):
        """The reverse accessor of a Multi-object field to its own type is the rebuilt class's."""
        self.create_custom_object_type_field(
            self.slb_cot,
            name='backups',
            type='multiobject',
            related_object_type=self.slb_object_type,
            related_name='primaries',
        )
        notes = self.create_custom_object_type_field(self.slb_cot, name='notes', type='text')
        slb_model = self.slb_cot.get_model()
        backup = slb_model.objects.create(name='SLB-B')
        primary = slb_model.objects.create(name='SLB-A')
        primary.backups.add(backup)

        slb_model = self._rebuild_after_renaming_another_field(notes)
        primaries = slb_model.objects.get(pk=backup.pk).primaries.all()
        self.assertIs(primaries.model, slb_model)
        self.assertEqual([p.pk for p in primaries], [primary.pk])

    def _check_reverse_accessor_uses_current_source_model(self, field_type, name, related_name):
        """Rebuilding the target while the source's cached class is out of date gives the accessor
        to the source's current class, without loading the source first."""
        self.create_custom_object_type_field(
            self.cert_cot,
            name=name,
            type=field_type,
            related_object_type=self.slb_object_type,
            related_name=related_name,
        )
        stale_cert_model = self.cert_cot.get_model()
        slb_model = self.slb_cot.get_model()
        slb = slb_model.objects.create(name='SLB-A')
        cert = stale_cert_model.objects.create(name='cert-1', **({name: slb} if field_type == 'object' else {}))
        if field_type == 'multiobject':
            getattr(cert, name).add(slb)

        # As if another worker changed both types: the cached classes are out of date.
        CustomObjectType.objects.filter(pk__in=[self.cert_cot.pk, self.slb_cot.pk]).update(
            cache_timestamp=timezone.now()
        )
        self.assertIs(CustomObjectType.get_cached_model(self.cert_cot.pk), stale_cert_model)
        # The target's class is rebuilt before the source's.
        slb_model = CustomObjectType.objects.get(pk=self.slb_cot.pk).get_model()
        certificates = getattr(slb_model.objects.get(pk=slb.pk), related_name).all()
        self.assertIsNot(certificates.model, stale_cert_model)
        self.assertIs(certificates.model, CustomObjectType.objects.get(pk=self.cert_cot.pk).get_model())
        self.assertEqual([c.pk for c in certificates], [cert.pk])

    def test_object_reverse_accessor_uses_current_source_model(self):
        self._check_reverse_accessor_uses_current_source_model('object', 'slb', 'certificate_of')

    def test_multiobject_reverse_accessor_uses_current_source_model(self):
        self._check_reverse_accessor_uses_current_source_model('multiobject', 'slbs', 'certificates')

    def test_out_of_date_registered_target_class_is_not_reused(self):
        """A source resolves its target to the current class, not an out-of-date registered one."""
        self.create_custom_object_type_field(
            self.cert_cot,
            name='slbs',
            type='multiobject',
            related_object_type=self.slb_object_type,
            related_name='certificates',
        )
        notes = self.create_custom_object_type_field(self.slb_cot, name='notes', type='text')
        self.cert_cot.get_model()
        stale_slb_model = self.slb_cot.get_model()

        # As if another worker renamed the field: the registered class keeps the old name.
        CustomObjectTypeField.objects.filter(pk=notes.pk).update(name='remarks')
        CustomObjectType.objects.filter(pk=self.slb_cot.pk).update(cache_timestamp=timezone.now())
        CustomObjectType.clear_model_cache()
        self.assertIs(django_apps.get_model(APP_LABEL, stale_slb_model.__name__), stale_slb_model)

        cert_model = CustomObjectType.objects.get(pk=self.cert_cot.pk).get_model()
        slb_model = cert_model._meta.get_field('slbs').related_model
        self.assertIsNot(slb_model, stale_slb_model)
        self.assertIn('remarks', [f.name for f in slb_model._meta.fields])
        self.assertIs(CustomObjectType.objects.get(pk=self.slb_cot.pk).get_model(), slb_model)

    def test_mutually_related_types_built_once_from_empty_cache(self):
        """Two types related both ways are each built once, and relate to each other's classes."""
        self.create_custom_object_type_field(
            self.cert_cot,
            name='slbs',
            type='multiobject',
            related_object_type=self.slb_object_type,
            related_name='certificates',
        )
        self.create_custom_object_type_field(
            self.slb_cot,
            name='holder',
            type='object',
            related_object_type=ObjectType.objects.get_for_model(self.cert_cot.get_model()),
            related_name='owned_slbs',
        )
        cert_model, slb_model = self.cert_cot.get_model(), self.slb_cot.get_model()
        cert = cert_model.objects.create(name='cert-1')
        slb = slb_model.objects.create(name='SLB-A', holder=cert)
        cert.slbs.add(slb)

        for first, second in ((self.cert_cot, self.slb_cot), (self.slb_cot, self.cert_cot)):
            with self.subTest(first=first.slug):
                # As in a worker after both types changed: nothing cached, registered classes out of date.
                CustomObjectType.objects.filter(pk__in=[self.cert_cot.pk, self.slb_cot.pk]).update(
                    cache_timestamp=timezone.now()
                )
                CustomObjectType.clear_model_cache()
                with mock.patch(
                    'netbox_custom_objects.models.generate_model', wraps=models_module.generate_model
                ) as generate:
                    CustomObjectType.objects.get(pk=first.pk).get_model()
                    cert_model = CustomObjectType.objects.get(pk=self.cert_cot.pk).get_model()
                    slb_model = CustomObjectType.objects.get(pk=self.slb_cot.pk).get_model()
                built = [call.args[0] for call in generate.call_args_list]
                self.assertCountEqual(built, [cert_model.__name__, slb_model.__name__])

                self.assertIs(cert_model._meta.get_field('slbs').related_model, slb_model)
                self.assertIs(slb_model._meta.get_field('holder').related_model, cert_model)
                certificates = slb_model.objects.get(pk=slb.pk).certificates.all()
                self.assertIs(certificates.model, cert_model)
                self.assertEqual([c.pk for c in certificates], [cert.pk])
                owned = cert_model.objects.get(pk=cert.pk).owned_slbs.all()
                self.assertIs(owned.model, slb_model)
                self.assertEqual([s.pk for s in owned], [slb.pk])

    def _build_target_while_source_build_fails(self, cert_current=False):
        """
        Relate Certificate and Vault types to SLB, then rebuild SLB while building its out-of-date
        Vault source fails.  The Certificate source is built before it, or with *cert_current*,
        stays cached and current.

        Return the Vault type and the class registered for SLB by the failed build.
        """
        self.create_custom_object_type_field(
            self.cert_cot,
            name='slbs',
            type='multiobject',
            related_object_type=self.slb_object_type,
            related_name='certificates',
        )
        vault_cot = self.create_custom_object_type(name='Vault', slug='vault')
        self.create_custom_object_type_field(vault_cot, name='name', label='Name', type='text', primary=True)
        self.create_custom_object_type_field(
            vault_cot,
            name='slbs',
            type='multiobject',
            related_object_type=self.slb_object_type,
            related_name='vaults',
        )
        cots = (self.cert_cot, vault_cot, self.slb_cot)
        for cot in cots:
            CustomObjectType.objects.get(pk=cot.pk).get_model()
        outdated = [vault_cot, self.slb_cot] if cert_current else cots
        CustomObjectType.objects.filter(pk__in=[cot.pk for cot in outdated]).update(cache_timestamp=timezone.now())

        get_model = CustomObjectType.get_model

        def failing_get_model(cot, *args, **kwargs):
            if cot.pk == vault_cot.pk:
                raise RuntimeError('source build failed')
            return get_model(cot, *args, **kwargs)

        with (
            mock.patch.object(CustomObjectType, 'get_model', failing_get_model),
            self.assertRaisesMessage(RuntimeError, 'source build failed'),
        ):
            CustomObjectType.objects.get(pk=self.slb_cot.pk).get_model()
        self.assertFalse(CustomObjectType.is_model_cached(self.slb_cot.pk))
        self.assertIsNone(model_in_generation(self.slb_cot.pk, None))
        model_name = self.slb_cot.get_table_model_name(self.slb_cot.pk).lower()
        return vault_cot, django_apps.all_models[APP_LABEL][model_name]

    def _check_target_rebuilt(self, slb_model, failed_slb_model):
        """*slb_model* is SLB's new class, with the reverse accessors of both sources."""
        self.assertIsNot(slb_model, failed_slb_model)
        self.assertIs(CustomObjectType.objects.get(pk=self.slb_cot.pk).get_model(), slb_model)
        cert_model = CustomObjectType.objects.get(pk=self.cert_cot.pk).get_model()
        vault_model = CustomObjectType.objects.get(pk=self.vault_cot.pk).get_model()
        slb = slb_model.objects.create(name='SLB-A')
        cert_model.objects.create(name='cert-1').slbs.add(slb)
        vault_model.objects.create(name='vault-1').slbs.add(slb)
        for accessor, source_model in (('certificates', cert_model), ('vaults', vault_model)):
            related = getattr(slb, accessor).all()
            self.assertIs(related.model, source_model)
            self.assertEqual(len(related), 1)

    def test_failed_source_build_leaves_target_uncached(self):
        """Rebuild a failed target when another source resolves it after the error clears."""
        self.vault_cot, failed_slb_model = self._build_target_while_source_build_fails()
        vault_model = CustomObjectType.objects.get(pk=self.vault_cot.pk).get_model()
        self._check_target_rebuilt(vault_model._meta.get_field('slbs').related_model, failed_slb_model)

    def test_failed_source_build_evicts_sources_built_for_target(self):
        """Evict sources from a failed build and reconnect them to the rebuilt target."""
        self.vault_cot, failed_slb_model = self._build_target_while_source_build_fails()
        self.assertFalse(CustomObjectType.is_model_cached(self.cert_cot.pk))
        cert_model = CustomObjectType.objects.get(pk=self.cert_cot.pk).get_model()
        self._check_target_rebuilt(cert_model._meta.get_field('slbs').related_model, failed_slb_model)

    def test_failed_source_build_evicts_current_sources_repointed_to_target(self):
        """Evict a cached, current source repointed to a failed target, and reconnect it to the rebuilt one."""
        self.vault_cot, failed_slb_model = self._build_target_while_source_build_fails(cert_current=True)
        self.assertFalse(CustomObjectType.is_model_cached(self.cert_cot.pk))
        cert_model = CustomObjectType.objects.get(pk=self.cert_cot.pk).get_model()
        self._check_target_rebuilt(cert_model._meta.get_field('slbs').related_model, failed_slb_model)

    def test_multiobject_field_without_related_name_has_no_reverse_accessor(self):
        """Without related_name, a MultiObject field has no reverse accessor on the related model."""
        self.create_custom_object_type_field(
            self.cert_cot,
            name='slbs',
            type='multiobject',
            related_object_type=self.slb_object_type,
        )
        self.cert_cot.get_model()
        slb_model = self.slb_cot.get_model()

        # No user-defined or auto-generated reverse accessor should exist.
        table_model_name = self.cert_cot.get_table_model_name(self.cert_cot.id).lower()
        self.assertFalse(
            hasattr(slb_model, 'slbs'),
            'MultiObject field without related_name should not create a reverse accessor.',
        )
        self.assertFalse(
            hasattr(slb_model, f'{table_model_name}_slbs_set'),
            'MultiObject field without related_name should not create an auto-generated reverse accessor.',
        )

    @tag('regression')
    def test_deleting_multiobject_field_deregisters_through_model(self):
        """
        After a multiobject field is deleted its through model must be removed
        from Django's app registry. Without the fix the cascade-delete collector
        still finds the model, queries the dropped table, and raises
        ProgrammingError when deleting any object that was a relation target
        of the field.
        """
        field = self.create_custom_object_type_field(
            self.cert_cot,
            name='related_slbs',
            type='multiobject',
            related_object_type=self.slb_object_type,
        )
        through_model_name = field.through_model_name.lower()
        self.assertIn(through_model_name, django_apps.all_models.get(APP_LABEL, {}))

        slb_model = self.slb_cot.get_model()
        slb_instance = slb_model.objects.create(name='SLB-To-Delete')

        field.delete()

        # Primary assertion: deleting a relation target must not raise ProgrammingError.
        # Without the fix this line raises:
        #   ProgrammingError: relation "custom_objects_<id>_related_slbs" does not exist
        # because the stale through model is still in apps.all_models and the
        # cascade-delete collector queries the already-dropped table.
        try:
            slb_instance.delete()
        except ProgrammingError as exc:
            self.fail(f'Deleting a related object raised ProgrammingError after field deletion: {exc}')

        self.assertNotIn(through_model_name, django_apps.all_models.get(APP_LABEL, {}))


class _Rollback(Exception):
    pass


class StaleReverseAccessorTestCase(CustomObjectsTestCase, TestCase):
    """A non-polymorphic field's old reverse accessor is removed when the type's model is regenerated."""

    def setUp(self):
        super().setUp()
        self.cot = self.create_custom_object_type(name='Widget', slug='widget')
        self.create_custom_object_type_field(self.cot, name='name', label='Name', type='text', primary=True)
        self.site_ct = self.get_site_object_type()
        self.addCleanup(self._remove_accessors)

    def _remove_accessors(self):
        # Test transactions roll back the database, not attributes set on Site.
        model_name = self.cot.get_table_model_name(self.cot.id).lower()
        for name in ('widgets', 'gadgets', f'{model_name}_site_set', f'{model_name}_location_set'):
            if name in Site.__dict__:
                delattr(Site, name)

    def _create_field(self, cot=None, **kwargs):
        defaults = {
            'name': 'site',
            'type': 'object',
            'related_object_type': self.site_ct,
            'related_name': 'widgets',
        }
        defaults.update(kwargs)
        field = self.create_custom_object_type_field(cot or self.cot, **defaults)
        (cot or self.cot).refresh_from_db()
        (cot or self.cot).get_model()
        return CustomObjectTypeField.objects.get(pk=field.pk)

    def _regenerate(self, cot=None):
        cot = cot or self.cot
        cot.refresh_from_db()
        return cot.get_model()

    def test_related_name_change_removes_old_accessor(self):
        field = self._create_field()
        self.assertIn('widgets', Site.__dict__)

        field.related_name = 'gadgets'
        field.save()
        model = self._regenerate()

        self.assertNotIn('widgets', Site.__dict__)
        self.assertIs(Site.gadgets.rel.field.model, model)

    def test_multiobject_related_name_change_removes_old_accessor(self):
        field = self._create_field(name='sites', type='multiobject')
        self.assertIn('widgets', Site.__dict__)

        field.related_name = 'gadgets'
        field.save()
        model = self._regenerate()

        self.assertNotIn('widgets', Site.__dict__)
        self.assertIs(Site.gadgets.rel.field.model, model)

    def _assert_proxy_target_related_name_change_removes_old_accessor(self, field_type, holder):
        self.addCleanup(lambda: [delattr(holder, n) for n in ('widgets', 'gadgets') if n in holder.__dict__])
        proxy_ct = ObjectType.objects.get_for_model(ScriptModule, for_concrete_model=False)
        field = self._create_field(name='module', type=field_type, related_object_type=proxy_ct)
        self.assertIn('widgets', holder.__dict__)

        field.related_name = 'gadgets'
        field.save()
        model = self._regenerate()

        self.assertNotIn('widgets', holder.__dict__)
        self.assertIs(ScriptModule.gadgets.rel.field.model, model)

    def test_related_name_change_on_proxy_target_removes_old_accessor(self):
        # Django sets an object field's accessor on the proxy's concrete model.
        self._assert_proxy_target_related_name_change_removes_old_accessor('object', ManagedFile)

    def test_multiobject_related_name_change_on_proxy_target_removes_old_accessor(self):
        self._assert_proxy_target_related_name_change_removes_old_accessor('multiobject', ScriptModule)

    def test_field_delete_removes_accessor(self):
        for field_type in ('object', 'multiobject'):
            with self.subTest(field_type=field_type):
                field = self._create_field(type=field_type)
                self.assertIn('widgets', Site.__dict__)

                field.delete()
                self._regenerate()

                self.assertNotIn('widgets', Site.__dict__)

    def test_field_rename_removes_auto_named_accessor(self):
        field = self._create_field(related_name='')
        model_name = self.cot.get_table_model_name(self.cot.id).lower()
        self.assertIn(f'{model_name}_site_set', Site.__dict__)

        field.name = 'location'
        field.save()
        self._regenerate()

        self.assertNotIn(f'{model_name}_site_set', Site.__dict__)
        self.assertIn(f'{model_name}_location_set', Site.__dict__)

    def test_accessor_taken_over_by_another_type_is_kept(self):
        field = self._create_field()
        field.related_name = 'gadgets'
        field.save()

        other_cot = self.create_custom_object_type(name='Gizmo', slug='gizmo')
        self._create_field(cot=other_cot)
        other_model = other_cot.get_model()
        self._regenerate()

        self.assertIs(Site.widgets.rel.field.model, other_model)

    def test_rolled_back_related_name_change_restores_accessor(self):
        field = self._create_field()

        with self.assertRaises(_Rollback), transaction.atomic():
            field.related_name = 'gadgets'
            field.save()
            self._regenerate()
            raise _Rollback
        model = self._regenerate()

        self.assertNotIn('gadgets', Site.__dict__)
        self.assertIs(Site.widgets.rel.field.model, model)

    def test_polymorphic_field_replaces_stale_accessor_in_another_worker(self):
        field = self._create_field()
        stale = Site.__dict__['widgets']
        field.delete()
        self._regenerate()
        self.create_polymorphic_field(self.cot, [self.site_ct], name='assigned_to', related_name='widgets')

        # A worker that hasn't regenerated the type since the delete still has the old accessor.
        setattr(Site, 'widgets', stale)
        CustomObjectType._reverse_accessor_cache[self.cot.id] = {('dcim.site', 'widgets')}
        CustomObjectType.clear_model_cache(self.cot.id)
        self._regenerate()

        self.assertIsInstance(Site.__dict__['widgets'], PolymorphicObjectReverseDescriptor)

    def test_custom_object_target_related_name_change_removes_old_accessor(self):
        target_cot = self.create_custom_object_type(name='Gizmo', slug='gizmo')
        self.create_custom_object_type_field(target_cot, name='name', type='text', primary=True)
        target_ct = ObjectType.objects.get_for_model(target_cot.get_model())
        field = self._create_field(name='gizmo', related_object_type=target_ct)
        target_model = self._regenerate(target_cot)
        self.assertIn('widgets', target_model.__dict__)

        field.related_name = 'gadgets'
        field.save()
        self._regenerate()

        self.assertNotIn('widgets', target_model.__dict__)

    def test_unresolved_target_is_recorded(self):
        """A target not generated yet (a string until Django resolves it) is still recorded."""
        target_cot = self.create_custom_object_type(name='Gizmo', slug='gizmo')
        self.create_custom_object_type_field(target_cot, name='name', type='text', primary=True)
        target_model = target_cot.get_model()
        target_ct = ObjectType.objects.get_for_model(target_model)
        self._create_field(name='gizmo', related_object_type=target_ct)
        fk = self.cot.get_model()._meta.get_field('gizmo')

        resolved = fk.remote_field.model
        fk.remote_field.model = f'{APP_LABEL}.{target_model.__name__}'
        try:
            accessors = _reverse_accessors(fk.model)
        finally:
            fk.remote_field.model = resolved

        self.assertIn((target_model._meta.label_lower, 'widgets'), accessors)

    def test_unchanged_self_referential_accessor_is_kept(self):
        ct = ObjectType.objects.get_for_model(self.cot.get_model())
        self._create_field(name='parent', related_object_type=ct, related_name='children')
        targets = []
        for name in ('notes', 'comments'):
            targets.append(self._regenerate()._meta.get_field('parent').remote_field.model)
            self.create_custom_object_type_field(self.cot, name=name, type='text')
        self._regenerate()

        for target in targets:
            self.assertIn('children', target.__dict__)

    def test_type_delete_removes_accessor(self):
        self._create_field()
        self.assertIn('widgets', Site.__dict__)

        self.cot.delete()

        self.assertNotIn('widgets', Site.__dict__)

    def test_unchanged_accessor_is_kept(self):
        self._create_field()
        self.create_custom_object_type_field(self.cot, name='notes', type='text')
        model = self._regenerate()

        self.assertIs(Site.widgets.rel.field.model, model)


class TargetsCustomObjectTypeTestCase(CustomObjectsTestCase, TestCase):
    """Unit tests for CustomObjectTypeField.targets_custom_object_type."""

    def test_true_for_field_targeting_another_cot(self):
        target_type = self.create_custom_object_type(name='TargetsCOTTarget', slug='targets-cot-target')
        source_type = self.create_custom_object_type(name='TargetsCOTSource', slug='targets-cot-source')
        target_ct = ObjectType.objects.get_for_model(target_type.get_model())
        field = self.create_custom_object_type_field(
            source_type,
            name='ref',
            type='object',
            related_object_type=target_ct,
        )
        self.assertTrue(field.targets_custom_object_type)

    def test_false_for_field_targeting_core_model(self):
        source_type = self.create_custom_object_type(name='TargetsCoreSource', slug='targets-core-source')
        field = self.create_custom_object_type_field(
            source_type,
            name='device',
            type='object',
            related_object_type=self.get_device_object_type(),
        )
        self.assertFalse(field.targets_custom_object_type)

    def test_false_for_polymorphic_field(self):
        source_type = self.create_custom_object_type(name='TargetsPolySource', slug='targets-poly-source')
        field = self.create_custom_object_type_field(
            source_type,
            name='holder',
            type='object',
            is_polymorphic=True,
        )
        self.assertFalse(field.targets_custom_object_type)

    def test_false_for_field_targeting_custom_object_type_model_itself(self):
        # netbox_custom_objects.customobjecttype shares APP_LABEL with dynamic
        # COT models but isn't one -- extract_cot_id_from_model_name() must
        # return None for it, not raise. Building this in memory rather than
        # saving: a real save() rejects this related_object_type outright, since
        # CustomObjectType itself isn't a "table<id>model" dynamic model, but the
        # property's own guard against it is worth testing directly.
        source_type = self.create_custom_object_type(name='TargetsCOTModelSource', slug='targets-cot-model-source')
        cot_ct = ObjectType.objects.get_for_model(CustomObjectType)
        field = CustomObjectTypeField(
            custom_object_type=source_type,
            name='cot_ref',
            type='object',
            related_object_type=cot_ct,
        )
        self.assertFalse(field.targets_custom_object_type)

    def test_false_for_no_related_object_type(self):
        source_type = self.create_custom_object_type(name='TargetsNoneSource', slug='targets-none-source')
        field = self.create_custom_object_type_field(source_type, name='label', type='text')
        self.assertFalse(field.targets_custom_object_type)


class NullRelatedObjectTypeTestCase(CustomObjectsTestCase, TestCase):
    """Regression tests for graceful handling of OBJECT/MULTIOBJECT fields whose
    related_object_type_id is NULL or points to a deleted ContentType.

    A NULL FK can occur when a COT field is created via direct DB manipulation or
    when the referenced ContentType is deleted.  All code paths that build the
    dynamic model or serializer must skip such fields rather than crashing.

    Covers the fixes in _fetch_and_generate_field_attrs (ContentType.DoesNotExist →
    NotImplementedError) and get_serializer_class (Meta.fields/attrs mismatch guard).
    """

    def _make_cot_with_null_object_field(self, name, slug, field_name='broken_ref'):
        cot = self.create_custom_object_type(name=name, slug=slug)
        self.create_custom_object_type_field(
            cot,
            name='title',
            label='Title',
            type='text',
            primary=True,
            required=True,
        )
        field = self.create_custom_object_type_field(
            cot,
            name=field_name,
            label='Broken Ref',
            type='object',
            related_object_type=self.get_site_object_type(),
        )
        # Force the FK to NULL to simulate stale/corrupt data (e.g. ContentType deleted)
        CustomObjectTypeField.objects.filter(pk=field.pk).update(related_object_type=None)
        CustomObjectType.clear_model_cache()
        return cot

    def test_get_model_skips_object_field_with_null_related_object_type(self):
        """get_model() must succeed and silently skip an OBJECT field whose
        related_object_type_id is NULL rather than raising ContentType.DoesNotExist."""
        cot = self._make_cot_with_null_object_field('NullRelObj', 'null-rel-obj')
        model = cot.get_model()
        self.assertIsNotNone(model)
        model_field_names = {f.name for f in model._meta.local_fields} | {
            f.name for f in model._meta.local_many_to_many
        }
        self.assertNotIn('broken_ref', model_field_names, 'Field with null FK must be absent from the generated model')
        self.assertIn('title', model_field_names, 'Normal fields must still be present')

    def test_get_serializer_class_handles_null_related_object_type(self):
        """get_serializer_class() must not raise AttributeError when an OBJECT field
        was skipped during model generation due to a NULL related_object_type_id.
        Regression for the Meta.fields/attrs mismatch that caused DRF to raise a
        validation error at serializer initialization time."""
        cot = self._make_cot_with_null_object_field('NullRelSerializer', 'null-rel-serializer')
        model = cot.get_model()
        serializer_cls = get_serializer_class(model)
        self.assertIsNotNone(serializer_cls)
        self.assertNotIn(
            'broken_ref', serializer_cls.Meta.fields, 'Null-FK field must not appear in serializer Meta.fields'
        )
        self.assertIn('title', serializer_cls.Meta.fields, 'Normal fields must still be present in serializer')


class LazyForeignKeySaveResolutionTestCase(CustomObjectsTestCase, TestCase):
    """Regression test for the save() path in CustomObjectTypeField.

    Verifies that creating a TYPE_OBJECT field via save() succeeds even when the
    target COT model has been removed from apps.all_models (the state left by
    tearDown() between test methods that add FK columns to existing COTs).
    """

    @classmethod
    def setUpTestData(cls):
        cls.target_type = CustomObjectType.objects.create(
            name='save_target',
            slug='save-target',
            verbose_name_plural='save_targets',
        )
        CustomObjectTypeField.objects.create(
            custom_object_type=cls.target_type,
            name='name',
            label='Name',
            type='text',
            primary=True,
            required=True,
        )
        cls.target_type.get_model()

    def test_save_object_field_when_target_absent_from_all_models(self):
        """save() must resolve the LazyFK target via cot.get_model() even when
        the target model is absent from apps.all_models."""
        target_model = self.target_type.get_model()
        target_model_name = target_model._meta.model_name

        source_type = CustomObjectType.objects.create(
            name='save_source',
            slug='save-source',
            verbose_name_plural='save_sources',
        )
        CustomObjectTypeField.objects.create(
            custom_object_type=source_type,
            name='name',
            label='Name',
            type='text',
            primary=True,
            required=True,
        )
        source_type.get_model()

        # Simulate tearDown removing the target model from the app registry
        django_apps.all_models.get(APP_LABEL, {}).pop(target_model_name, None)
        CustomObjectType.clear_model_cache()

        # ObjectType lookup works via ContentType DB row — unaffected by registry removal
        target_ot = ObjectType.objects.get(app_label=APP_LABEL, model=target_model_name)

        # This save() call must not raise ValueError about remote_field.model being a string
        field = CustomObjectTypeField.objects.create(
            custom_object_type=source_type,
            name='target_ref',
            label='Target Ref',
            type='object',
            related_object_type=target_ot,
        )
        self.assertEqual(field.name, 'target_ref')
        self.assertEqual(field.type, 'object')


class MultiObjectDefaultTestCase(CustomObjectsTestCase, TestCase):
    """A new multi-object field's default is filled into existing objects once, however the field is added."""

    def setUp(self):
        super().setUp()
        self.site_a = Site.objects.create(name='Default A', slug='default-a')
        self.site_b = Site.objects.create(name='Default B', slug='default-b')
        self.cot = self.create_simple_custom_object_type(name='mo_default', slug='mo-default')
        model = self.cot.get_model()
        self.first = model.objects.create(name='first')
        self.second = model.objects.create(name='second')

    def _add_field(self, default=None, **kwargs):
        return self.create_custom_object_type_field(
            self.cot,
            name='sites',
            type='multiobject',
            related_object_type=self.get_site_object_type(),
            default=[self.site_a.pk, self.site_b.pk] if default is None else default,
            **kwargs,
        )

    def _sites(self, obj):
        return set(self.cot.get_model(no_cache=True).objects.get(pk=obj.pk).sites.values_list('pk', flat=True))

    def test_new_field_fills_existing_objects(self):
        self._add_field()
        self.assertEqual(self._sites(self.first), {self.site_a.pk, self.site_b.pk})
        self.assertEqual(self._sites(self.second), {self.site_a.pk, self.site_b.pk})

    def test_missing_default_ids_are_ignored(self):
        self._add_field(default=[self.site_a.pk, 999_999])
        self.assertEqual(self._sites(self.first), {self.site_a.pk})

    def test_changing_the_default_leaves_existing_objects_alone(self):
        field = self._add_field(default=[self.site_a.pk])
        self.cot.get_model(no_cache=True).objects.get(pk=self.first.pk).sites.clear()
        field = CustomObjectTypeField.objects.get(pk=field.pk)
        field.default = [self.site_b.pk]
        field.save()
        self.assertEqual(self._sites(self.first), set())
        self.assertEqual(self._sites(self.second), {self.site_a.pk})

    def test_editing_the_field_in_the_form_leaves_cleared_values_alone(self):
        from netbox_custom_objects.forms import CustomObjectTypeFieldForm

        field = self._add_field()
        self.cot.get_model(no_cache=True).objects.get(pk=self.first.pk).sites.clear()

        field = CustomObjectTypeField.objects.get(pk=field.pk)
        unbound = CustomObjectTypeFieldForm(instance=field)
        data = {name: unbound[name].value() for name in unbound.fields}
        data = {name: value for name, value in data.items() if value is not None}
        data['default'] = json.dumps(field.default)
        data['label'] = 'Renamed label'
        form = CustomObjectTypeFieldForm(instance=field, data=data)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        self.assertEqual(CustomObjectTypeField.objects.get(pk=field.pk).label, 'Renamed label')
        self.assertEqual(self._sites(self.first), set())

    def test_custom_object_target(self):
        target = self.create_simple_custom_object_type(name='mo_default_target', slug='mo-default-target')
        peer = target.get_model().objects.create(name='peer')
        self.create_custom_object_type_field(
            self.cot, name='peers', type='multiobject', related_object_type=target.object_type, default=[peer.pk]
        )
        obj = self.cot.get_model(no_cache=True).objects.get(pk=self.first.pk)
        self.assertEqual(list(obj.peers.values_list('pk', flat=True)), [peer.pk])

    def test_schema_apply_fills_existing_objects(self):
        from netbox_custom_objects.schema.executor import apply_document
        from netbox_custom_objects.schema.exporter import export_cot

        self.cot.refresh_from_db()
        type_def = export_cot(self.cot)
        type_def['fields'].append(
            {
                'id': self.cot.next_schema_id + 1,
                'name': 'sites',
                'type': 'multiobject',
                'related_object_type': 'dcim/site',
                'default': [self.site_a.pk],
            }
        )
        apply_document({'schema_version': '1', 'types': [type_def]})
        self.assertEqual(self._sites(self.first), {self.site_a.pk})


class ValidationBoundsTestCase(CustomObjectsTestCase, TestCase):
    """Minimum and maximum values: fractional for decimals, whole numbers for integers."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.cot = cls.create_custom_object_type(name='bounds', slug='bounds')

    def test_decimal_field_keeps_fractional_bounds(self):
        field = self.create_custom_object_type_field(
            self.cot,
            name='ratio',
            type='decimal',
            validation_minimum=Decimal('0.5'),
            validation_maximum=Decimal('99.99'),
        )
        field.refresh_from_db()
        self.assertEqual(field.validation_minimum, Decimal('0.5'))
        self.assertEqual(field.validation_maximum, Decimal('99.99'))

        model = self.cot.get_model()
        model(ratio=Decimal('0.5')).full_clean()
        for value in (Decimal('0.1'), Decimal('100')):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                model(ratio=value).full_clean()
        with self.assertRaisesMessage(ValidationError, 'Value must be at least 0.5'):
            field.validate(Decimal('0.1'))

    def test_bound_with_too_many_decimal_places_rejected(self):
        field = CustomObjectTypeField(
            custom_object_type=self.cot, name='ratio', type='decimal', validation_minimum=Decimal('0.12345')
        )
        with self.assertRaises(ValidationError) as cm:
            field.full_clean()
        self.assertIn('validation_minimum', cm.exception.message_dict)

    def test_integer_field_rejects_fractional_bounds(self):
        for kwargs in (
            {'type': 'integer'},
            {'type': 'array', 'array_element_type': 'integer'},
        ):
            for attr in ('validation_minimum', 'validation_maximum'):
                with self.subTest(**kwargs, attr=attr):
                    field = CustomObjectTypeField(custom_object_type=self.cot, name='count', **kwargs)
                    setattr(field, attr, Decimal('6.25'))
                    with self.assertRaises(ValidationError) as cm:
                        field.full_clean()
                    self.assertEqual(cm.exception.message_dict[attr], ['Must be a whole number for integer values.'])

    def test_decimal_array_bounds_match_element_places(self):
        def field(bound):
            return CustomObjectTypeField(
                custom_object_type=self.cot,
                name='ratios',
                type='array',
                array_element_type='decimal',
                validation_minimum=bound,
            )

        field(Decimal('0.12')).full_clean()
        with self.assertRaises(ValidationError) as cm:
            field(Decimal('0.125')).full_clean()
        self.assertEqual(
            cm.exception.message_dict['validation_minimum'],
            ['Must have no more than 2 decimal places for decimal array elements.'],
        )

    def test_non_finite_bounds_rejected(self):
        for field_type in ('integer', 'decimal'):
            for bound in (float('inf'), float('nan')):
                with self.subTest(type=field_type, bound=bound):
                    field = CustomObjectTypeField(
                        custom_object_type=self.cot, name='n', type=field_type, default=1, validation_minimum=bound
                    )
                    with self.assertRaises(ValidationError) as cm:
                        field.full_clean()
                    self.assertIn('validation_minimum', cm.exception.message_dict)

    def test_fractional_bound_digits_limited(self):
        for bound, ok in (
            (Decimal('12345678901.2345'), True),  # 15 digits
            (Decimal('99999999999.99999'), False),  # too many places anyway
            (Decimal('999999999999.9999'), False),  # 16 digits
            (Decimal('1000000000000000000'), True),  # whole numbers can use the full width
        ):
            with self.subTest(bound=bound):
                field = CustomObjectTypeField(
                    custom_object_type=self.cot, name='ratio', type='decimal', validation_maximum=bound
                )
                if ok:
                    field.full_clean()
                else:
                    with self.assertRaises(ValidationError):
                        field.full_clean()

    def test_bounds_shown_without_trailing_zeros(self):
        self.create_custom_object_type_field(
            self.cot, name='ratio', type='decimal', validation_minimum=Decimal('0.5'), validation_maximum=Decimal('100')
        )
        self.create_custom_object_type_field(
            self.cot, name='ratios', type='array', array_element_type='decimal', validation_minimum=Decimal('0.5')
        )
        self.cot.refresh_from_db()
        model = self.cot.get_model()
        with self.assertRaisesMessage(ValidationError, 'greater than or equal to 0.5.'):
            model(ratio=Decimal('0.1')).full_clean()
        with self.assertRaisesMessage(ValidationError, 'less than or equal to 100.'):
            model(ratio=Decimal('101')).full_clean()
        with self.assertRaisesMessage(ValidationError, 'greater than or equal to 0.5.'):
            model(ratios=[Decimal('0.1')]).full_clean()

        table = CustomObjectTypeFieldTable(CustomObjectTypeField.objects.filter(name='ratio'))
        row = table.rows[0]
        self.assertEqual((row.get_cell('validation_minimum'), row.get_cell('validation_maximum')), ('0.5', '100'))

    def test_integer_field_limits_are_ints(self):
        field = self.create_custom_object_type_field(
            self.cot, name='count', type='integer', validation_minimum=1, validation_maximum=10
        )
        field.refresh_from_db()
        field_type = FIELD_TYPE_CLASS['integer']()
        for limits in (field_type.get_form_field(field), field_type.get_serializer_field(field)):
            with self.subTest(limits=type(limits).__name__):
                self.assertEqual((limits.min_value, limits.max_value), (1, 10))
                self.assertIs(type(limits.min_value), int)
        with self.assertRaisesMessage(ValidationError, 'Value must be at least 1'):
            field.validate(0)
