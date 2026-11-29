-- Explicit, additive parent/child catalog graph for the universal catalog importer.
begin;

create table if not exists eh_quad.eh_catalog_relationships (
  parent_catalog_id text not null references eh_quad.eh_catalogs(catalog_id) on delete restrict,
  child_catalog_id text not null references eh_quad.eh_catalogs(catalog_id) on delete restrict,
  relationship_type text not null,
  relationship_value text not null,
  created_at timestamptz not null default now(),
  primary key (parent_catalog_id, child_catalog_id, relationship_type, relationship_value),
  check (parent_catalog_id <> child_catalog_id),
  check (length(trim(relationship_type)) > 0),
  check (length(trim(relationship_value)) > 0)
);

create index if not exists eh_catalog_relationships_child
  on eh_quad.eh_catalog_relationships(child_catalog_id);
create index if not exists eh_catalog_relationships_parent
  on eh_quad.eh_catalog_relationships(parent_catalog_id);

alter table eh_quad.eh_catalog_relationships enable row level security;

grant usage on schema eh_quad to service_role;
grant select on eh_quad.eh_catalog_relationships to service_role;

commit;
