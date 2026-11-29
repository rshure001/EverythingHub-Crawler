-- Explicit many-to-many record membership across root catalogs and subcatalogs.
begin;

create table if not exists eh_quad.eh_catalog_record_memberships (
  record_id text not null references eh_quad.eh_catalog_records(record_id) on delete cascade,
  catalog_id text not null references eh_quad.eh_catalogs(catalog_id) on delete restrict,
  membership_type text not null default 'catalog',
  created_at timestamptz not null default now(),
  primary key (record_id, catalog_id),
  check (length(trim(membership_type)) > 0)
);

create index if not exists eh_catalog_record_memberships_catalog
  on eh_quad.eh_catalog_record_memberships(catalog_id, record_id);

create index if not exists eh_catalog_record_memberships_record
  on eh_quad.eh_catalog_record_memberships(record_id);

alter table eh_quad.eh_catalog_record_memberships enable row level security;

grant usage on schema eh_quad to service_role;
grant select on eh_quad.eh_catalog_record_memberships to service_role;

commit;
