-- Runs once, when the Postgres volume is first created. Keycloak (if bundled) keeps its data here.
CREATE DATABASE keycloak OWNER rag_user;
