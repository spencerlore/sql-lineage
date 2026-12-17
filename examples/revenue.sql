-- Revenue by country for shipped orders, and how it compares with the best country.
with shipped as (
    select o.id, o.customer_id
    from orders o
    where o.status = 'shipped'
),
revenue as (
    select s.customer_id, sum(l.quantity * l.price) as amount
    from shipped s
    join order_lines l on l.order_id = s.id
    group by s.customer_id
)
select
    country,
    count(*) as customers,
    sum(amount) as revenue,
    sum(amount) / max(sum(amount)) over () as share_of_best
from revenue r
join customers c on c.id = r.customer_id
group by country
