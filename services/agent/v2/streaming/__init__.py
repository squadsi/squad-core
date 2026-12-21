"""Customer streaming — curated, redacted progress events.

See CUSTOMER_STREAMING_CURATION_PLAN.md. This package owns the single
curation chokepoint: internal progress events → customer-safe
CustomerEvents. Pure core here; the send door (customer_out) + persistence
+ SSE wire it later.
"""
