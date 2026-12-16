"""只供 MockTransport 构造完整的已知测试响应。"""


def answer(name, options, choice, confidence):
    return {"name": name, "type": "choice", "choice": choice, "confidence": confidence,
            "probabilities": [{"value": option, "probability": confidence if option == choice else
                (1 - confidence) / (len(options) - 1)} for option in options]}
