//! Authentication and security primitives (Argon2id, OTP, JWT token rotation).

pub mod jwt;
pub mod otp;
pub mod password;

pub use jwt::{
    ACCESS_AUDIENCE, ACCESS_TOKEN_TYPE, Claims, ROTATION_GRACE_SECS, RefreshOutcome,
    blacklist_access_token, generate_access_token, generate_access_token_issued_at,
    generate_refresh_token, invalidate_user_tokens, is_token_blacklisted, is_user_token_revoked,
    revoke_all_user_sessions, revoke_family_on_reuse, revoke_other_user_sessions,
    revoke_refresh_token, rotation_grace_key, session_id, store_refresh_token,
    validate_and_rotate_refresh_token, verify_access_token,
};
pub use jwt::{
    SessionMeta, SessionRecord, is_session_revoked, issue_access_token, list_sessions,
    revoke_other_sessions_keeping, revoke_session, revoke_session_tokens, touch_session,
};
pub use otp::{
    PendingRegistration, claim_code_quota, ensure_guesses_left, hash_otp, registration_key,
    release_code_quota, start_registration, verify_registration,
};
pub use password::{Argon2Gate, DUMMY_ARGON2_HASH, hash_password, verify_password};
