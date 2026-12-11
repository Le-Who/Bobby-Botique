INSERT INTO public.global_settings (key_name, value_data)
VALUES ('live_audio_enabled', 'on')
ON CONFLICT (key_name) DO NOTHING;
