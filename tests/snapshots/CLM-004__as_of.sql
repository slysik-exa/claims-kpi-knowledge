WITH periods AS (
    SELECT CAST(? AS varchar(10)) AS period_label, CAST(? AS date) AS as_of
),
claims AS (
    SELECT f.claim_sk AS id, f.reported_date AS reported_date, COALESCE(dim_adjuster.adjuster_name, '(Unknown)') AS adjuster
    FROM semantic.fact_claim AS f
    LEFT JOIN semantic.dim_adjuster AS dim_adjuster ON dim_adjuster.adjuster_sk = f.adjuster_sk
),
latest AS (
    SELECT p.period_label, e.claim_sk AS claim_id, e.status AS status,
        ROW_NUMBER() OVER (PARTITION BY p.period_label, e.claim_sk ORDER BY e.effective_date DESC, CASE WHEN e.status IN ('open') THEN 1 ELSE 0 END DESC) AS rn
    FROM periods AS p
    JOIN semantic.claim_status_change AS e ON e.effective_date <= p.as_of
),
open_at AS (
    SELECT p.period_label, c.id, c.adjuster, DATEDIFF(day, c.reported_date, p.as_of) AS age_days
    FROM periods AS p
    JOIN claims AS c ON c.reported_date <= p.as_of
    LEFT JOIN latest AS l ON l.period_label = p.period_label AND l.claim_id = c.id AND l.rn = 1
    WHERE COALESCE(l.status, 'open') IN ('open')
),
m_open_claims AS (
    SELECT o.period_label, o.adjuster, COUNT(*) AS value
    FROM open_at AS o
    GROUP BY o.period_label, o.adjuster
),
keys AS (
    SELECT period_label, adjuster FROM m_open_claims
)
SELECT TOP (200) p.period_label,
       p.as_of,
       k.adjuster,
       COALESCE(m1.value, 0) AS adjuster_caseload
FROM keys AS k
JOIN periods AS p ON p.period_label = k.period_label
LEFT JOIN m_open_claims AS m1 ON m1.period_label = k.period_label AND m1.adjuster = k.adjuster
ORDER BY p.as_of, k.adjuster;
-- params: ["2025-09-30", "2025-09-30"]
