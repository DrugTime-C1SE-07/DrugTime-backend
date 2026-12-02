-- Additive query indexes for Admin PDPL access logs inspection (task 6.11).

CREATE INDEX IF NOT EXISTS access_logs_accessed_at_idx
    ON public.access_logs (accessed_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS access_logs_result_accessed_at_idx
    ON public.access_logs (result, accessed_at DESC, id DESC);
