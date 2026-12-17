WITH periods AS (
    SELECT CAST(? AS varchar(10)) AS period_label, CAST(? AS date) AS as_of
),
claims AS (
    SELECT f.claim_sk AS id, f.reported_date AS reported_date
    FROM semantic.fact_claim AS f
),
latest AS (
    SELECT p.period_label, e.claim_sk AS claim_id, e.status AS status,
        ROW_NUMBER() OVER (PARTITION BY p.period_label, e.claim_sk ORDER BY e.effective_date DESC, CASE WHEN e.status IN ('open') THEN 1 ELSE 0 END DESC) AS rn
    FROM periods AS p
    JOIN semantic.claim_status_change AS e ON e.effective_date <= p.as_of
),
open_at AS (
    SELECT p.period_label, c.id, DATEDIFF(day, c.reported_date, p.as_of) AS age_days
    FROM periods AS p
    JOIN claims AS c ON c.reported_date <= p.as_of
    LEFT JOIN latest AS l ON l.period_label = p.period_label AND l.claim_id = c.id AND l.rn = 1
    WHERE COALESCE(l.status, 'open') IN ('open')
),
m_old_open_claims AS (
    SELECT o.period_label, COUNT(*) AS value
    FROM open_at AS o
    WHERE o.age_days > 365
    GROUP BY o.period_label
),
m_open_claims AS (
    SELECT o.period_label, COUNT(*) AS value
    FROM open_at AS o
    GROUP BY o.period_label
),
keys AS (
    SELECT p.period_label FROM periods AS p
)
SELECT TOP (200) p.period_label,
       p.as_of,
       COALESCE(m1.value, 0) * 100.0 / NULLIF(COALESCE(m2.value, 0), 0) AS open_claims_older_than_threshold_pct
FROM keys AS k
JOIN periods AS p ON p.period_label = k.period_label
LEFT JOIN m_old_open_claims AS m1 ON m1.period_label = k.period_label
LEFT JOIN m_open_claims AS m2 ON m2.period_label = k.period_label
ORDER BY p.as_of;
-- params: ["2025-09-30", "2025-09-30"]
