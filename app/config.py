from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

_BACKEND_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    database_url: str = "postgresql+psycopg://studio:studio@localhost:5432/studio"
    secret_key: str = "dev-only-change-me"
    access_token_minutes: int = 60 * 24
    storage_dir: str = str(_BACKEND_DIR / "storage")

    # LLM global settings
    llm_provider: str = "mock"
    llm_timeout_seconds: float = 30.0
    llm_max_output_tokens: int = 16384
    llm_max_output_tokens_storyboard: int = 32768
    llm_temperature: float = 0.7

    # Script generation settings
    script_speaking_rate_wps: float = 2.4
    script_default_target_duration: float | None = None

    # Gemini settings
    gemini_api_key: str | None = None
    gemini_model: str | None = None
    gemini_thinking_level: str = "low"  # low | medium | high

    # OpenAI settings
    openai_api_key: str | None = None
    openai_model: str | None = None
    openai_reasoning_effort: str | None = None  # low | medium | high (if model supports it)

    # Optional per-task overrides (task: script, storyboard, metadata, factcheck, creative_direction, video_bible)
    llm_provider_script: str | None = None
    llm_model_script: str | None = None
    llm_provider_storyboard: str | None = None
    llm_model_storyboard: str | None = None
    llm_provider_metadata: str | None = None
    llm_model_metadata: str | None = None
    llm_provider_factcheck: str | None = None
    llm_model_factcheck: str | None = None
    llm_provider_creative_direction: str | None = None
    llm_model_creative_direction: str | None = None
    llm_provider_video_bible: str | None = None
    llm_model_video_bible: str | None = None

    # Image generation settings
    image_provider: str = "mock"  # mock | openai
    openai_image_api_key: str | None = None
    openai_image_model: str | None = None
    openai_image_size: str = "1024x1536"
    openai_image_quality: str = "low"
    openai_image_est_cost_usd: float | None = None
    image_budget_usd: float = 0.50
    image_max_per_video: int = 75
    image_max_unique_per_video: int = 75
    image_max_generation_attempts: int = 100
    image_timeout_seconds: float = 120.0

    # Voiceover generation settings
    voiceover_provider: str = "mock"  # mock | kokoro
    kokoro_model_path: str = str(_BACKEND_DIR / "storage/models/kokoro/kokoro-v1.0.onnx")
    kokoro_voices_path: str = str(_BACKEND_DIR / "storage/models/kokoro/voices-v1.0.bin")
    voiceover_default_voice: str = "am_adam"
    voiceover_default_speed: float = 1.0
    voiceover_timeout_seconds: float = 60.0
    voiceover_start_silence_seconds: float = 0.75
    voiceover_opening_hook_pause_seconds: float = 0.75
    voiceover_end_silence_seconds: float = 1.0

    # Render generation settings
    render_fps: int = 30
    render_width: int = 1080
    render_height: int = 1920
    render_timeout_seconds: float = 300.0

    # Subtitles generation settings
    subtitles_provider: str = "acoustic"  # acoustic | vosk | mock
    vosk_model_path: str = str(_BACKEND_DIR / "storage/models/vosk")

    # Audio library & discovery settings
    audio_auto_discovery_enabled: bool = False
    audio_library_dir: str = str(_BACKEND_DIR / "storage/audio_library")

    @property
    def resolved_storage_dir(self) -> Path:
        p = Path(self.storage_dir)
        if not p.is_absolute():
            return (_BACKEND_DIR / p).resolve()
        return p.resolve()

    @property
    def resolved_audio_library_dir(self) -> Path:
        p = Path(self.audio_library_dir)
        if not p.is_absolute():
            return (_BACKEND_DIR / p).resolve()
        return p.resolve()


settings = Settings()
