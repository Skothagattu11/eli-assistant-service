-- 007: voice notes, photos and short videos sent to Eli from the app.
--
-- The app uploads to the private bucket `eli-media` under its own folder
-- (<auth.uid()>/...), then sends the path with the chat message; the messaging
-- service reads it with the service key (app/services/eli_media.py). Files are
-- deleted after 30 days by the scheduler (eli_media.purge_expired), which asks
-- fn_eli_media_expired for the names and removes them through the storage API.

ALTER TABLE public.eli_messages ADD COLUMN IF NOT EXISTS attachments jsonb;

INSERT INTO storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
VALUES ('eli-media', 'eli-media', false, 26214400,
        ARRAY['image/jpeg','image/png','image/webp','image/heic','image/heif',
              'audio/mp4','audio/m4a','audio/x-m4a','audio/aac','audio/mpeg','audio/wav','audio/x-wav','audio/webm','audio/ogg',
              'video/mp4','video/quicktime'])
ON CONFLICT (id) DO UPDATE SET public = false, file_size_limit = EXCLUDED.file_size_limit,
                               allowed_mime_types = EXCLUDED.allowed_mime_types;

-- A member writes, reads and deletes only inside their own folder.
DROP POLICY IF EXISTS eli_media_insert_own ON storage.objects;
CREATE POLICY eli_media_insert_own ON storage.objects FOR INSERT TO authenticated
  WITH CHECK (bucket_id = 'eli-media' AND (storage.foldername(name))[1] = auth.uid()::text);
DROP POLICY IF EXISTS eli_media_select_own ON storage.objects;
CREATE POLICY eli_media_select_own ON storage.objects FOR SELECT TO authenticated
  USING (bucket_id = 'eli-media' AND (storage.foldername(name))[1] = auth.uid()::text);
DROP POLICY IF EXISTS eli_media_delete_own ON storage.objects;
CREATE POLICY eli_media_delete_own ON storage.objects FOR DELETE TO authenticated
  USING (bucket_id = 'eli-media' AND (storage.foldername(name))[1] = auth.uid()::text);

CREATE OR REPLACE FUNCTION public.fn_eli_media_expired(p_days int DEFAULT 30, p_limit int DEFAULT 500)
RETURNS TABLE(name text) LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO 'public', 'storage' AS $$
  SELECT o.name FROM storage.objects o
   WHERE o.bucket_id = 'eli-media' AND o.created_at < now() - make_interval(days => greatest(p_days, 1))
   ORDER BY o.created_at LIMIT least(greatest(p_limit, 1), 1000);
$$;
REVOKE ALL ON FUNCTION public.fn_eli_media_expired(int, int) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.fn_eli_media_expired(int, int) TO service_role;
