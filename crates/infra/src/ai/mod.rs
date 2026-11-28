//! Embedding provider trait and factory.

pub mod embedding;

pub use embedding::{
    EmbeddingProvider, MockEmbeddingProvider, TeiEmbeddingProvider, build_embedding_provider,
};
