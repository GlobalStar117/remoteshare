# Third-party notice

The Python files in this folder (`dit.py`, `dit_modules.py`, `modules.py`, `speaker.py`) and the two
`config_*.json` files are taken from **MeanVC2** by Guobin Ma, Yuxuan Xia, Yuepeng Jiang, Dake Guo,
Hanke Xie, Jingbin Hu, Yanbo Wang, Lei Xie and Pengcheng Zhu (ASLP@NPU):

- Code: https://github.com/ASLP-lab/MeanVC2 (commit `13acf84c1bf135ea5edad9c245b345289b06b33e`)
- Weights: https://huggingface.co/ASLP-lab/MeanVC2 (revision `39cdd19522fe896c227da691314d9a0e3b995486`)
- Paper: https://arxiv.org/abs/2606.09050
- License: Apache License 2.0 — http://www.apache.org/licenses/LICENSE-2.0

Modifications: `speaker.py` can load the WavLM config from a dict or a JSON file; `modules.py` caches the
streaming attention mask per sequence length (it was rebuilt on every call).

`wavlm_large_cfg.json` is the `cfg` entry of Microsoft's WavLM-Large checkpoint
(https://github.com/microsoft/unilm/tree/master/wavlm, MIT License).

The speaker encoder weights (`wavlm_large_finetune.pth`) are Microsoft's WavLM-Large + ECAPA-TDNN
speaker-verification checkpoint from the UniSpeech project
(https://github.com/microsoft/UniSpeech/tree/main/downstreams/speaker_verification, MIT License).

The MeanVC2 authors state: *"Users must obtain proper consent from individuals whose voices are being
converted or used as references. We strongly discourage any malicious use including impersonation,
fraud, or creating misleading audio content."*
