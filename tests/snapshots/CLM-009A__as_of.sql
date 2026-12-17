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
    SELECT p.period_label, c.id, DATEDIFF(day, c.reported_date, p.as_of) AS age_days, CASE WHEN DATEDIFF(day, c.reported_date, p.as_of) <= 30 THEN '0-30' WHEN DATEDIFF(day, c.reported_date, p.as_of) <= 90 THEN '31-90' WHEN DATEDIFF(day, c.reported_date, p.as_of) <= 180 THEN '91-180' WHEN DATEDIFF(day, c.reported_date, p.as_of) <= 365 THEN '181-365' WHEN DATEDIFF(day, c.reported_date, p.as_of) <= 730 THEN '366-730' ELSE '731+' END AS age_band
    FROM periods AS p
    JOIN claims AS c ON c.reported_date <= p.as_of
    LEFT JOIN latest AS l ON l.period_label = p.period_label AND l.claim_id = c.id AND l.rn = 1
    WHERE COALESCE(l.status, 'open') IN ('open')
),
bands AS (
    SELECT b.band_no, b.age_band FROM (VALUES (1, '0-30'), (2, '31-90'), (3, '91-180'), (4, '181-365'), (5, '366-730'), (6, '731+')) AS b (band_no, age_band)
),
m_open_claims AS (
    SELECT o.period_label, o.age_band, COUNT(*) AS value
    FROM open_at AS o
    GROUP BY o.period_label, o.age_band
),
keys AS (
    SELECT p.period_label, b.age_band FROM periods AS p CROSS JOIN bands AS b
)
SELECT TOP (200) p.period_label,
       p.as_of,
       k.age_band,
       COALESCE(m1.value, 0) AS open_claims_by_age_band
FROM keys AS k
JOIN periods AS p ON p.period_label = k.period_label
JOIN bands AS b ON b.age_band = k.age_band
LEFT JOIN m_open_claims AS m1 ON m1.period_label = k.period_label AND m1.age_band = k.age_band
ORDER BY p.as_of, b.band_no;
-- params: ["2025-09-30", "2025-09-30"]
