-- adhoc-20261209-meal-suggestion-latency (AC8): retry failed meal images after 10 minutes.
--
-- Until now a failed (or stale pending) image row could only be reserved again after 24 hours,
-- so a single transient Pixabay/Storage error showed the default dish image to every user for a
-- whole day. The worker now retries transient errors and falls back to shorter queries, and the
-- row may be re-reserved 10 minutes after it was last touched.
--
-- Only the retry interval changes. Signature, SECURITY DEFINER, search_path, the ready/pending
-- branches and the grants stay exactly as in 20261116070000_meal_suggestion_images.sql.
--    pending younger than 2 minutes → reuse; ready → reuse;
--    failed / stale pending → retry when last touched more than 10 minutes ago.

CREATE OR REPLACE FUNCTION ai_meal_reserve_image(p_dish_key text, p_query text)
RETURNS TABLE (image_id bigint, status text, enqueue boolean)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
#variable_conflict use_column
DECLARE
    r meal_images%ROWTYPE;
BEGIN
    IF p_dish_key IS NULL OR length(p_dish_key) NOT BETWEEN 1 AND 120
       OR p_query IS NULL OR length(p_query) NOT BETWEEN 1 AND 60 THEN
        RAISE EXCEPTION 'invalid meal image reservation' USING ERRCODE = '22023';
    END IF;

    INSERT INTO meal_images (dish_key, image_query, status)
    VALUES (p_dish_key, p_query, 'pending')
    ON CONFLICT (dish_key) DO NOTHING
    RETURNING * INTO r;
    IF FOUND THEN
        RETURN QUERY SELECT r.id, 'pending'::text, true;
        RETURN;
    END IF;

    SELECT * INTO r FROM meal_images m WHERE m.dish_key = p_dish_key FOR UPDATE;
    IF r.status = 'ready' THEN
        RETURN QUERY SELECT r.id, 'ready'::text, false;
    ELSIF r.status = 'pending' AND r.updated_at >= now() - interval '2 minutes' THEN
        RETURN QUERY SELECT r.id, 'pending'::text, false;
    ELSIF r.updated_at < now() - interval '10 minutes' THEN
        UPDATE meal_images m
        SET status = 'pending', image_query = p_query, updated_at = now()
        WHERE m.id = r.id;
        RETURN QUERY SELECT r.id, 'pending'::text, true;
    ELSE
        RETURN QUERY SELECT r.id, 'failed'::text, false;
    END IF;
END
$$;

REVOKE ALL ON FUNCTION ai_meal_reserve_image(text, text)
    FROM PUBLIC, anon, authenticated, service_role, worker_role;
GRANT EXECUTE ON FUNCTION ai_meal_reserve_image(text, text) TO api_role;
