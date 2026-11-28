-- Ring Leader on Snowflake (D36), step 1 of 3: role, warehouse, database, schemas, users.
-- NOT YET VERIFIED against a real account. Run once as ACCOUNTADMIN in a Snowsight worksheet.
-- Replace <LOADER_PUBLIC_KEY> with the body of rsa_key.pub (no BEGIN/END lines); see README.

use role accountadmin;

-- An extra-small warehouse that suspends after a minute idle: loads are a few rows per call.
create warehouse if not exists RINGLEADER_WH
  warehouse_size = 'XSMALL' auto_suspend = 60 auto_resume = true initially_suspended = true;

create database if not exists RINGLEADER;
create schema if not exists RINGLEADER.RAW comment = 'Calls as they happened, after both redaction passes';
create schema if not exists RINGLEADER.CURATED comment = 'What the post-call crew made of each call';

-- The worker's role: write rows, nothing else.
create role if not exists RINGLEADER_LOADER;
grant usage on warehouse RINGLEADER_WH to role RINGLEADER_LOADER;
grant usage on database RINGLEADER to role RINGLEADER_LOADER;
grant usage on schema RINGLEADER.RAW to role RINGLEADER_LOADER;
grant usage on schema RINGLEADER.CURATED to role RINGLEADER_LOADER;
grant select, insert, delete on future tables in schema RINGLEADER.RAW to role RINGLEADER_LOADER;
grant select, insert, delete on future tables in schema RINGLEADER.CURATED to role RINGLEADER_LOADER;

-- People asking questions: read everything, use Cortex AI functions and Cortex Analyst.
create role if not exists RINGLEADER_ANALYST;
grant usage on warehouse RINGLEADER_WH to role RINGLEADER_ANALYST;
grant usage on database RINGLEADER to role RINGLEADER_ANALYST;
grant usage on all schemas in database RINGLEADER to role RINGLEADER_ANALYST;
grant select on future tables in schema RINGLEADER.RAW to role RINGLEADER_ANALYST;
grant select on future tables in schema RINGLEADER.CURATED to role RINGLEADER_ANALYST;
grant create semantic view on schema RINGLEADER.CURATED to role RINGLEADER_ANALYST;
grant database role SNOWFLAKE.CORTEX_USER to role RINGLEADER_ANALYST;
grant role RINGLEADER_ANALYST to role sysadmin;

-- The worker signs in with a key pair, never a password (a service user can't have one).
create user if not exists RINGLEADER_LOADER
  type = service
  default_role = RINGLEADER_LOADER
  default_warehouse = RINGLEADER_WH
  rsa_public_key = '<LOADER_PUBLIC_KEY>'
  comment = 'Ring Leader post-call worker';
grant role RINGLEADER_LOADER to user RINGLEADER_LOADER;
