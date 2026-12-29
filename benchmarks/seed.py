"""Creates the benchmark user, workspace and token. Prints only the workspace id."""
import os

import django

django.setup()

from django.contrib.auth import get_user_model
from rest_framework.authtoken.models import Token

from core.models import Organization

User = get_user_model()
Organization.objects.filter(owner__username="bench").delete()
User.objects.filter(username="bench").delete()
# A signal creates the user's default workspace (FREE plan) with the OWNER role.
user = User.objects.create_user(username="bench", email="bench@example.com", password=None)
Token.objects.create(user=user, key=os.environ["AUTH_TOKEN"])
print(Organization.objects.get(owner=user).id)
