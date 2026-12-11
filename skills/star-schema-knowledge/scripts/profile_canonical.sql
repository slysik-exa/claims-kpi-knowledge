/* Profile one canonical silver table before writing or refreshing its contract (canonical/CE-*.yaml).
   Read only: SELECTs against the silver database. Run on Synapse serverless (T-SQL) connected to the silver database.
   Replace <table>, <table>_key, <fk_column>, <target_table> and <target_table>_key. Keyword table names need
   brackets: [user], [group].

   Fills these contract fields:
     profile.rows, profile.business_key_distinct      -> query 1
     columns[].null_means (how many NULLs)            -> query 2 (generates the SQL to run)
     relationships[].profile {matched, set}           -> query 3, once per foreign key
     code_list used_by and labels                     -> query 4, once per code column
*/

-- 1. Rows and distinct business keys (they must be equal for the business key to define the grain)
SELECT COUNT(*) AS rows_total, COUNT(DISTINCT <table>_key) AS business_key_distinct,
       COUNT(*) - COUNT(<table>_key) AS business_key_nulls
FROM dbo.[<table>];

-- 2. NULL count of every column: run this, copy the generated statement from the result, run that
SELECT 'SELECT ' + STRING_AGG(CAST('SUM(CASE WHEN [' + COLUMN_NAME + '] IS NULL THEN 1 ELSE 0 END) AS [' + COLUMN_NAME + ']'
                                    AS VARCHAR(MAX)), ', ')
       + ' FROM dbo.[<table>];' AS null_profile_sql
FROM INFORMATION_SCHEMA.COLUMNS
WHERE TABLE_SCHEMA = 'dbo' AND TABLE_NAME = '<table>';

-- 3. Join rate of one foreign key: "set" rows have the key, "matched" rows find the target.
--    matched / set under 0.95 on a required join blocks the fact (DR-013).
SELECT SUM(CASE WHEN s.<fk_column> IS NOT NULL THEN 1 ELSE 0 END) AS [set],
       SUM(CASE WHEN t.<target_table>_key IS NOT NULL THEN 1 ELSE 0 END) AS matched
FROM dbo.[<table>] s
LEFT JOIN dbo.[<target_table>] t ON t.<target_table>_key = s.<fk_column>;

-- 4. Values of one code column (labels come from the source typelist, never from these values)
SELECT TOP 50 <code_column> AS code, COUNT(*) AS rows_with_code
FROM dbo.[<table>]
GROUP BY <code_column>
ORDER BY COUNT(*) DESC;

-- 5. Longest value of each string column and largest amount (check they fit the platform's varchar_lengths and DECIMAL(18,2))
SELECT MAX(LEN(<string_column>)) AS max_length FROM dbo.[<table>];
SELECT MAX(ABS(<amount_column>)) AS max_abs_amount FROM dbo.[<table>];

-- 6. Date range of each date column (sets the date dimension range and spots impossible dates)
SELECT MIN(<date_column>) AS earliest, MAX(<date_column>) AS latest, COUNT(*) - COUNT(<date_column>) AS nulls
FROM dbo.[<table>];
