from fastapi import Request

from researchflow.runtime import Services


def get_services(request: Request) -> Services:
    return request.app.state.services
