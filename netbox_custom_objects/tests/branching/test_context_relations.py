"""
Object fields between custom object types, after one process has used main and a branch.

Main and each branch build their own class for a type, while the app registry holds main's.
An object field must target its own context's class, or querying or assigning it by an
instance of that class fails Django's isinstance checks.
"""

from unittest import mock

from django.db import transaction
from django.utils import timezone

from core.models import ObjectType
from dcim.models import Site
from netbox_custom_objects import models as models_module
from netbox_custom_objects.models import CustomObjectType, CustomObjectTypeField

from .base import HAS_BRANCHING, BranchingTestBase, _make_request, _provision_branch, _TestBase

if HAS_BRANCHING:
    from netbox_branching.utilities import activate_branch

    from netbox.context_managers import event_tracking


class _RolledBack(Exception):
    pass


def _field_names(model):
    return [f.name for f in model._meta.fields]


class ObjectFieldBranchContextTestCase(BranchingTestBase, _TestBase):
    def setUp(self):
        super().setUp()
        with event_tracking(self.request):
            self.products = CustomObjectType.objects.create(name='product', slug='products')
            CustomObjectTypeField.objects.create(
                custom_object_type=self.products, name='name', type='text', primary=True
            )
            self.services = CustomObjectType.objects.create(name='service', slug='services')
            CustomObjectTypeField.objects.create(
                custom_object_type=self.services, name='name', type='text', primary=True
            )
            CustomObjectTypeField.objects.create(
                custom_object_type=self.services,
                name='product',
                type='object',
                related_object_type=self.products.object_type,
                related_name='services',
            )
            service_model, product_model = self._models(self.services, self.products)
            service_model.objects.create(name='svc-1', product=product_model.objects.create(name='prod-1'))
        self.branch = _provision_branch('Context Branch', 'iterative', self.user)
        with activate_branch(self.branch), event_tracking(_make_request(self.user)):
            CustomObjectTypeField.objects.create(custom_object_type=self.products, name='sku', type='text')
            CustomObjectTypeField.objects.create(custom_object_type=self.services, name='tier', type='text')
        self.addCleanup(CustomObjectType.clear_model_cache)

    def _models(self, *cots):
        return [CustomObjectType.objects.get(pk=cot.pk).get_model() for cot in cots]

    def _check(self, first, second):
        """Load the two types' models in this order, then use the object field both ways."""
        loaded = dict(zip((first, second), self._models(first, second), strict=True))
        service_model, product_model = loaded[self.services], loaded[self.products]
        self.assertIs(service_model._meta.get_field('product').related_model, product_model)
        product = product_model.objects.get(name='prod-1')
        self.assertEqual(list(service_model.objects.filter(product=product).values_list('name', flat=True)), ['svc-1'])
        self.assertIs(service_model(name='new', product=product).product, product)
        # The reverse accessor is on this context's target class and returns this context's sources.
        services = product.services.all()
        self.assertIs(services.model, service_model)
        self.assertEqual([s.name for s in services], ['svc-1'])
        return service_model, product_model

    def _check_main_and_branch(self, first, second):
        # Main, the branch, then both again: each switch leaves the other context's classes
        # cached in the process.
        for _ in range(2):
            service_model, product_model = self._check(first, second)
            self.assertNotIn('sku', _field_names(product_model))
            self.assertNotIn('tier', _field_names(service_model))
            with activate_branch(self.branch):
                service_model, product_model = self._check(first, second)
                self.assertIn('sku', _field_names(product_model))
                self.assertIn('tier', _field_names(service_model))

    def test_target_type_loaded_first(self):
        self._check_main_and_branch(self.products, self.services)

    def test_source_type_loaded_first(self):
        self._check_main_and_branch(self.services, self.products)

    def test_related_name_change_in_branch_moves_accessor(self):
        self._check_main_and_branch(self.products, self.services)
        with activate_branch(self.branch), event_tracking(_make_request(self.user)):
            field = CustomObjectTypeField.objects.get(custom_object_type=self.services, name='product')
            field.related_name = 'offerings'
            field.save()
            service_model, product_model = self._models(self.services, self.products)
            product = product_model.objects.get(name='prod-1')
            self.assertFalse(hasattr(product_model, 'services'))
            self.assertIs(product.offerings.model, service_model)
        # Main's accessor is unchanged.
        service_model, product_model = self._models(self.services, self.products)
        self.assertIs(product_model.objects.get(name='prod-1').services.model, service_model)

    def test_field_delete_in_branch_removes_accessor(self):
        self._check_main_and_branch(self.products, self.services)
        with activate_branch(self.branch), event_tracking(_make_request(self.user)):
            CustomObjectTypeField.objects.get(custom_object_type=self.services, name='product').delete()
            _service_model, product_model = self._models(self.services, self.products)
            self.assertFalse(hasattr(product_model, 'services'))
        service_model, product_model = self._models(self.services, self.products)
        self.assertIs(product_model.objects.get(name='prod-1').services.model, service_model)

    def test_type_delete_in_branch_removes_accessor(self):
        self._check_main_and_branch(self.products, self.services)
        with activate_branch(self.branch), event_tracking(_make_request(self.user)):
            CustomObjectType.objects.get(pk=self.services.pk).delete()
            (product_model,) = self._models(self.products)
            self.assertFalse(hasattr(product_model, 'services'))
        service_model, product_model = self._models(self.services, self.products)
        self.assertIs(product_model.objects.get(name='prod-1').services.model, service_model)

    def test_type_delete_in_branch_rolled_back_keeps_accessor(self):
        self._check_main_and_branch(self.products, self.services)
        with activate_branch(self.branch), event_tracking(_make_request(self.user)):
            with self.assertRaises(_RolledBack), transaction.atomic(using=self.branch.connection_name):
                CustomObjectType.objects.get(pk=self.services.pk).delete()
                raise _RolledBack
            # Before anything rebuilds the service class, which would put the accessor back.
            (product_model,) = self._models(self.products)
            self.assertEqual([s.name for s in product_model.objects.get(name='prod-1').services.all()], ['svc-1'])
            service_model, _product_model = self._check(self.services, self.products)
            self.assertIn('tier', _field_names(service_model))

    def test_out_of_date_target_class_is_not_used(self):
        with activate_branch(self.branch):
            (stale_product_model,) = self._models(self.products)
            # As if another worker changed the type: its cached class is now out of date.
            CustomObjectType.objects.filter(pk=self.products.pk).update(cache_timestamp=timezone.now())
            CustomObjectType.clear_model_cache(self.services.pk)
            (service_model,) = self._models(self.services)
            self.assertIsNot(service_model._meta.get_field('product').related_model, stale_product_model)
            self._check(self.services, self.products)


class SelfReferentialObjectFieldBranchContextTestCase(BranchingTestBase, _TestBase):
    def setUp(self):
        super().setUp()
        with event_tracking(self.request):
            self.devices = CustomObjectType.objects.create(name='device', slug='devices')
            CustomObjectTypeField.objects.create(
                custom_object_type=self.devices, name='name', type='text', primary=True
            )
            CustomObjectTypeField.objects.create(
                custom_object_type=self.devices,
                name='parent',
                type='object',
                related_object_type=self.devices.object_type,
                related_name='children',
            )
            model = self._model()
            model.objects.create(name='child', parent=model.objects.create(name='parent'))
        self.branch = _provision_branch('Context Branch', 'iterative', self.user)
        with activate_branch(self.branch), event_tracking(_make_request(self.user)):
            CustomObjectTypeField.objects.create(custom_object_type=self.devices, name='rack', type='text')
        self.addCleanup(CustomObjectType.clear_model_cache)

    def _model(self):
        return CustomObjectType.objects.get(pk=self.devices.pk).get_model()

    def _check(self):
        model = self._model()
        self.assertIs(model._meta.get_field('parent').related_model, model)
        parent = model.objects.get(name='parent')
        self.assertEqual(list(model.objects.filter(parent=parent).values_list('name', flat=True)), ['child'])
        self.assertIs(model(name='new', parent=parent).parent, parent)
        children = parent.children.all()
        self.assertIs(children.model, model)
        self.assertEqual([c.name for c in children], ['child'])
        return model

    def test_main_and_branch(self):
        for _ in range(2):
            self.assertNotIn('rack', _field_names(self._check()))
            with activate_branch(self.branch):
                self.assertIn('rack', _field_names(self._check()))


class MultiObjectFieldBranchContextTestCase(BranchingTestBase, _TestBase):
    def setUp(self):
        super().setUp()
        with event_tracking(self.request):
            self.products = CustomObjectType.objects.create(name='product', slug='products')
            CustomObjectTypeField.objects.create(
                custom_object_type=self.products, name='name', type='text', primary=True
            )
            self.services = CustomObjectType.objects.create(name='service', slug='services')
            CustomObjectTypeField.objects.create(
                custom_object_type=self.services, name='name', type='text', primary=True
            )
            CustomObjectTypeField.objects.create(
                custom_object_type=self.services,
                name='bundled',
                type='multiobject',
                related_object_type=self.products.object_type,
                related_name='bundles',
            )
            service_model, product_model = self._models(self.services, self.products)
            service_model.objects.create(name='svc-1').bundled.set([product_model.objects.create(name='prod-1')])
        self.branch = _provision_branch('Context Branch', 'iterative', self.user)
        # The branch relates another service to the product, so each context has its own sources.
        with activate_branch(self.branch), event_tracking(_make_request(self.user)):
            service_model, product_model = self._models(self.services, self.products)
            service_model.objects.create(name='svc-2').bundled.set([product_model.objects.get(name='prod-1')])
        self.addCleanup(CustomObjectType.clear_model_cache)

    def _models(self, *cots):
        return [CustomObjectType.objects.get(pk=cot.pk).get_model() for cot in cots]

    def _check(self, accessor='bundles', expected=None, order=None):
        """Verify the reverse accessor within the active branch context."""
        if expected is None:
            expected = ('svc-1', 'svc-2') if CustomObjectType._active_branch_id() else ('svc-1',)
        order = order or (self.services, self.products)
        loaded = dict(zip(order, self._models(*order), strict=True))
        service_model, product_model = loaded[self.services], loaded[self.products]
        services = getattr(product_model.objects.get(name='prod-1'), accessor).all()
        self.assertIs(services.model, service_model)
        self.assertEqual(sorted(s.name for s in services), list(expected))
        return service_model, product_model

    def _check_uncached(self, order):
        """Load both types in *order* with neither cached in the active context."""
        for cot in order:
            CustomObjectType.clear_model_cache(cot.pk)
        self._check(order=order)

    def _check_main_and_branch(self, order):
        # Main, the branch, then both again: each switch leaves the other context's classes
        # cached in the process.
        for _ in range(2):
            self._check_uncached(order)
            with activate_branch(self.branch):
                self._check_uncached(order)

    def test_target_type_loaded_first(self):
        self._check_main_and_branch((self.products, self.services))

    def test_source_type_loaded_first(self):
        self._check_main_and_branch((self.services, self.products))

    def test_target_type_changed_in_branch(self):
        self._check()
        with activate_branch(self.branch), event_tracking(_make_request(self.user)):
            self._check()
            # The product's class is rebuilt; the accessor moves to the new class.
            CustomObjectTypeField.objects.create(custom_object_type=self.products, name='sku', type='text')
            _service_model, product_model = self._check()
            self.assertIn('sku', _field_names(product_model))
        _service_model, product_model = self._check()
        self.assertNotIn('sku', _field_names(product_model))

    def test_related_name_change_in_branch_moves_accessor(self):
        self._check_main_and_branch((self.products, self.services))
        with activate_branch(self.branch), event_tracking(_make_request(self.user)):
            field = CustomObjectTypeField.objects.get(custom_object_type=self.services, name='bundled')
            field.related_name = 'packages'
            field.save()
            _service_model, product_model = self._check('packages')
            self.assertFalse(hasattr(product_model, 'bundles'))
        # Main's accessor is unchanged.
        _service_model, product_model = self._check()
        self.assertFalse(hasattr(product_model, 'packages'))

    def test_field_delete_in_branch_removes_accessor(self):
        self._check_main_and_branch((self.products, self.services))
        with activate_branch(self.branch), event_tracking(_make_request(self.user)):
            CustomObjectTypeField.objects.get(custom_object_type=self.services, name='bundled').delete()
            _service_model, product_model = self._models(self.services, self.products)
            self.assertFalse(hasattr(product_model, 'bundles'))
        # Main's accessor is unchanged.
        self._check()

    def test_field_added_in_branch(self):
        self._check()
        with activate_branch(self.branch), event_tracking(_make_request(self.user)):
            CustomObjectTypeField.objects.create(
                custom_object_type=self.services,
                name='extras',
                type='multiobject',
                related_object_type=self.products.object_type,
                related_name='extra_for',
            )
            service_model, product_model = self._models(self.services, self.products)
            service_model.objects.get(name='svc-1').extras.set([product_model.objects.get(name='prod-1')])
            self._check('extra_for', expected=('svc-1',))
            self._check()
        # Main doesn't have the field.
        _service_model, product_model = self._check()
        self.assertFalse(hasattr(product_model, 'extra_for'))

    def test_mutually_related_types_built_once_in_branch(self):
        with activate_branch(self.branch), event_tracking(_make_request(self.user)):
            CustomObjectTypeField.objects.create(
                custom_object_type=self.products,
                name='featured',
                type='object',
                related_object_type=self.services.object_type,
                related_name='featured_on',
            )
            service_model, product_model = self._models(self.services, self.products)
            product = product_model.objects.get(name='prod-1')
            product.featured = service_model.objects.get(name='svc-1')
            product.save()

            for order in ((self.services, self.products), (self.products, self.services)):
                with self.subTest(first=order[0].slug):
                    # As in a worker after both types changed: nothing cached, registered classes out of date.
                    CustomObjectType.objects.filter(pk__in=[self.services.pk, self.products.pk]).update(
                        cache_timestamp=timezone.now()
                    )
                    CustomObjectType.clear_model_cache()
                    with mock.patch(
                        'netbox_custom_objects.models.generate_model', wraps=models_module.generate_model
                    ) as generate:
                        self._models(*order)
                        service_model, product_model = self._models(self.services, self.products)
                    built = [call.args[0] for call in generate.call_args_list]
                    self.assertCountEqual(built, [service_model.__name__, product_model.__name__])

                    self.assertIs(service_model._meta.get_field('bundled').related_model, product_model)
                    self.assertIs(product_model._meta.get_field('featured').related_model, service_model)
                    product = product_model.objects.get(name='prod-1')
                    self.assertIs(product.featured.__class__, service_model)
                    self._check(expected=('svc-1', 'svc-2'))
                    featured_on = service_model.objects.get(name='svc-1').featured_on.all()
                    self.assertIs(featured_on.model, product_model)
                    self.assertEqual([p.name for p in featured_on], ['prod-1'])

    def test_field_to_core_model_added_in_branch(self):
        with activate_branch(self.branch), event_tracking(_make_request(self.user)):
            site = Site.objects.create(name='Site 1', slug='site-1')
            CustomObjectTypeField.objects.create(
                custom_object_type=self.services,
                name='sites',
                type='multiobject',
                related_object_type=ObjectType.objects.get_for_model(Site),
                related_name='branch_services',
            )
            (service_model,) = self._models(self.services)
            field = service_model._meta.get_field('sites')
            # Preserve through-model initialization without modifying the shared Site model.
            self.assertEqual(field.m2m_column_name(), 'source_id')
            self.assertEqual(field.m2m_reverse_name(), 'target_id')
            self.assertFalse(hasattr(Site, 'branch_services'))
            service = service_model.objects.get(name='svc-1')
            service.sites.set([site])
            self.assertEqual(list(service_model.objects.filter(sites=site)), [service])

    def test_branch_model_leaves_main_accessor_on_core_model(self):
        with event_tracking(self.request):
            site = Site.objects.create(name='Site 1', slug='site-1')
            CustomObjectTypeField.objects.create(
                custom_object_type=self.services,
                name='sites',
                type='multiobject',
                related_object_type=ObjectType.objects.get_for_model(Site),
                related_name='site_services',
            )
            (main_service_model,) = self._models(self.services)
            main_service_model.objects.get(name='svc-1').sites.set([site])
        main_accessor = Site.__dict__['site_services']
        branch = _provision_branch('Site Branch', 'iterative', self.user)
        with activate_branch(branch), event_tracking(_make_request(self.user)):
            CustomObjectTypeField.objects.create(custom_object_type=self.services, name='tier', type='text')
            (branch_service_model,) = self._models(self.services)
            self.assertIsNot(branch_service_model, main_service_model)
            self.assertIn('sites', [f.name for f in branch_service_model._meta.many_to_many])
        # Building the branch's class left main's accessor on Site.
        self.assertIs(Site.__dict__['site_services'], main_accessor)
        services = Site.objects.get(pk=site.pk).site_services.all()
        self.assertIs(services.model, main_service_model)
        self.assertEqual([s.name for s in services], ['svc-1'])
