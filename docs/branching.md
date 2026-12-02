# Using NetBox Custom Objects with NetBox Branching

Custom Objects fully supports [NetBox Branching](https://netboxlabs.com/docs/extensions/branching/). Custom Object Types, their fields and constraints, and the custom objects themselves can all be created, changed and deleted in a branch, then synced, merged and reverted like any other NetBox object.

!!! tip
    If you have any questions, the best place to start is the GitHub [discussions](https://github.com/netboxlabs/netbox-custom-objects/discussions). If you are a NetBox Labs customer, you can also contact support.

## Requirements

Using Custom Objects together with NetBox Branching requires:

- NetBox 4.6.2 or later
- netbox-branching 1.0.4 or later (published on PyPI as `netboxlabs-netbox-branching`)

These requirements apply only when `netbox_branching` is in `PLUGINS`. Without it, the standard [compatibility matrix](https://github.com/netboxlabs/netbox-custom-objects/blob/main/COMPATIBILITY.md) applies.

NetBox runs these system checks at startup:

| Check | Level | Meaning |
|-------|-------|---------|
| `netbox_custom_objects.E001` | Error | NetBox is older than 4.6.2. |
| `netbox_custom_objects.E002` | Error | netbox-branching is older than 1.0.4. |
| `netbox_custom_objects.W001` | Warning | netbox-branching is installed, but its version can't be determined (for example, an editable checkout without package metadata), so the 1.0.4 requirement can't be verified. |
| `netbox_custom_objects.W004` | Warning | netbox-branching's `exempt_models` includes Custom Objects models (see below). |

## Setup

1. Install and configure netbox-branching as described in its [installation guide](https://netboxlabs.com/docs/extensions/branching/), including its `DATABASES` and `DATABASE_ROUTERS` settings.

    You can install both plugins at compatible versions with the `branching` extra:

    ```no-highlight
    pip install "netboxlabs-netbox-custom-objects[branching]"
    ```

2. Add both plugins to `PLUGINS` in `configuration.py`:

    ```python
    PLUGINS = [
        'netbox_custom_objects',
        'netbox_branching',
    ]
    ```

Custom Objects needs no branching-specific configuration.

!!! warning
    Remove Custom Object Type models from NetBox Branching's `exempt_models` if you followed the earlier setup guidance. Until then, schema changes to exempt models require leaving the active branch. Custom objects remain editable in branches. Metadata changes to exempt types, such as descriptions, are written to main.

## How It Works

Custom Object Types, their fields and constraints, and custom objects work in branches like any other NetBox object: create, change and delete them in a branch, then sync, merge and revert it as described in the [netbox-branching documentation](https://netboxlabs.com/docs/extensions/branching/). What's specific to Custom Objects:

- **Schema changes stay in the branch.** Creating or deleting a Custom Object Type, and adding, renaming, retyping or deleting a field, change the database tables in the branch's own schema. Main's tables are unchanged until the branch is merged.
- **Field renames.** If a field is renamed in both main and the branch, merging keeps the branch's name.
- **Portable schema.** A [portable schema document](portable-schema.md) can be applied in a branch. Over the REST API, select the branch with the `X-NetBox-Branch` header.
- **GraphQL.** The GraphQL API follows the active branch, so its custom object types and fields match the branch's Custom Object Types.
- **Deleting types in main.** Deletion is blocked if an active branch has changed the type's objects or added a field referencing it. Merge or delete the listed branches first. Unaffected branches can sync the deletion.

## Upgrades

When an upgrade adds columns to Custom Object Type tables, `manage.py migrate` updates every active branch as well as main. Running `manage.py upgrade_custom_objects` with no `--cot` option does the same. Branches that are missing their schema or have migrations pending are skipped, and you can run the command again once those branches are migrated. With `--cot`, only main is updated.

## Known Limitations

- **Reverting a deleted Custom Object Type doesn't restore its objects.** If a Custom Object Type is deleted in a branch and the branch is merged and then reverted, the type, its fields and its table come back with their original IDs, but its objects don't. Deleting the type drops its table directly, so there is no change record for each object to replay.
- **Polymorphic Multi-object fields need netbox-branching 1.2.4 or later.** Older releases don't give a new branch its own copy of the table of a polymorphic Multi-object field that already exists in main, so changes to that field's values in the branch are made in main. Fields added in the branch, or synced into it from main, get their own copy either way. netbox-branching 1.2.4 requires NetBox 4.7. Branches created before upgrading still don't have their own copy, so merge or delete them.
- **Reverting after type deletion.** A merged branch cannot be reverted if a Custom Object Type whose objects it changed has since been deleted in main.
- **Deleting an object in a branch whose Custom Object Types differ from main's.** Deleting an object that custom objects can point at (for example a Site) follows main's definition of each Custom Object Type. If the branch's table for a type doesn't have a column that main's definition uses, the deletion is refused: for example, after a field is renamed or deleted in the branch, or added in main and not yet synced. Syncing the branch fixes the cases caused by changes in main; for changes made in the branch, delete the object after the branch is merged. A sync is refused the same way if main deleted an object that objects in the branch point at, and then changed their type. It stays refused, so merge the branch without syncing, or undo main's change to the type.
- **Reverse relations for polymorphic fields.** For a polymorphic field added in a branch, its reverse relation on the target models (the field's **Related name**) isn't available until the branch is merged.
