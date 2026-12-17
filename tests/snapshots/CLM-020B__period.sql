WITH periods AS (
    SELECT CAST(? AS varchar(24)) AS period_label, CAST(? AS date) AS period_start, CAST(? AS date) AS period_end
),
claims AS (
    SELECT f.claim_sk AS id, f.reported_date AS reported_date, f.catastrophe_sk AS catastrophe
    FROM semantic.fact_claim AS f
),
m_catastrophe_claims AS (
    SELECT p.period_label, COUNT(*) AS value
    FROM periods AS p
    JOIN claims AS c ON c.reported_date >= p.period_start AND c.reported_date < p.period_end
    WHERE c.catastrophe IS NOT NULL AND c.catastrophe <> -1
    GROUP BY p.period_label
),
m_new_claims AS (
    SELECT p.period_label, COUNT(*) AS value
    FROM periods AS p
    JOIN claims AS c ON c.reported_date >= p.period_start AND c.reported_date < p.period_end
    GROUP BY p.period_label
),
keys AS (
    SELECT p.period_label FROM periods AS p
)
SELECT TOP (200) p.period_label,
       p.period_start,
       p.period_end,
       COALESCE(m1.value, 0) * 100.0 / NULLIF(COALESCE(m2.value, 0), 0) AS catastrophe_claim_share_pct
FROM keys AS k
JOIN periods AS p ON p.period_label = k.period_label
LEFT JOIN m_catastrophe_claims AS m1 ON m1.period_label = k.period_label
LEFT JOIN m_new_claims AS m2 ON m2.period_label = k.period_label
ORDER BY p.period_start;
-- params: ["2025-07-01 to 2025-10-01", "2025-07-01", "2025-10-01"]
