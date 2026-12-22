# embeddings

The bundled embedding model (guide §4): `init.sh` pulls it, refuses weights that do not
match the digest pinned in `stack/images.env`, and applies `num_thread` = the container's
CPU limit on the same model name. `Modelfile.tmpl` documents the Modelfile it applies.
