-- Execute as the migration owner after creating the two restricted logins.
-- Project creation registers immutable ownership. Only the builder registers releases.
GRANT USAGE ON SCHEMA semantica_search TO semantica_runtime, semantica_builder;
GRANT SELECT ON semantica_search.projects, semantica_search.releases
    TO semantica_runtime, semantica_builder;
GRANT INSERT ON semantica_search.projects TO semantica_runtime;
GRANT INSERT ON semantica_search.releases TO semantica_builder;
