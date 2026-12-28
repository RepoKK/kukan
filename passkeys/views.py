"""Logging in with a passkey (WebAuthn), beside the password.

Both adding one and logging in take two requests: `begin` hands out a random
challenge, the device signs it, `finish` checks the signature. In between the
challenge is in a signed cookie, not in the session: anybody may ask for one,
and each would leave a row in the session table.
"""
import json
import logging
from urllib.parse import urlsplit

import webauthn
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, update_session_auth_hash
from django.contrib.auth.decorators import login_not_required
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render, resolve_url
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST, require_safe
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from kukan.login_limit import is_blocked

from .models import Passkey

logger = logging.getLogger(__name__)

COOKIE = 'passkey_challenge'
MAX_AGE = 5 * 60  # seconds
REFUSED = 'パスキーを確認できませんでした。もう一度お試しください。'


class Refused(Exception):
    """Carries what to tell the visitor."""


def expected(request):
    """The site as the browser sees it. get_host() only accepts ALLOWED_HOSTS."""
    origin = f'{request.scheme}://{request.get_host()}'
    return {'expected_origin': origin, 'expected_rp_id': urlsplit(origin).hostname}


def refuse(message, status=400):
    return JsonResponse({'error': message}, status=status)


def read_json(request):
    try:
        data = json.loads(request.body)
    except ValueError:
        data = None
    return data if isinstance(data, dict) else {}


def send_challenge(request, options, purpose):
    response = HttpResponse(webauthn.options_to_json(options), content_type='application/json')
    response.set_signed_cookie(
        COOKIE, bytes_to_base64url(options.challenge), salt=purpose, max_age=MAX_AGE,
        secure=request.is_secure(), httponly=True, samesite='Strict')
    return response


def verified(request, purpose, verify, credential, **kwargs):
    """What the library makes of the device's answer. Each challenge counts once."""
    challenge = request.get_signed_cookie(COOKIE, default='', salt=purpose, max_age=MAX_AGE)
    if not challenge or not isinstance(credential, dict):
        raise Refused(REFUSED)
    try:
        result = verify(credential=credential, expected_challenge=base64url_to_bytes(challenge),
                        require_user_verification=True, **expected(request), **kwargs)
    except (WebAuthnException, ValueError, TypeError, KeyError, AttributeError) as e:
        # The last four: the library parses whatever a visitor cares to send.
        logger.warning('passkey refused: %s', type(e).__name__)
        raise Refused(REFUSED) from e
    if not cache.add(f'passkey-used:{challenge}', True, MAX_AGE):
        logger.warning('passkey refused: challenge used before')
        raise Refused(REFUSED)
    return result


def add_purpose(request):
    return f'passkey-add:{request.user.pk}'


@require_safe
def passkey_list(request):
    return render(request, 'passkeys/list.html', {'passkeys': Passkey.objects.filter(user=request.user)})


@require_POST
def begin_add(request):
    # The password again: a session left open on some device must not be enough
    # to add a way in that outlives it.
    user = authenticate(request, username=request.user.get_username(),
                        password=str(read_json(request).get('password', '')))
    if user != request.user:
        return refuse('ログインの失敗が続いたため、一時的に受け付けていません。' if is_blocked(request)
                      else 'パスワードが正しくありません。', 403)
    if user.password != request.user.password:
        # Checking it stored it with a newer hash, which ends every session.
        update_session_auth_hash(request, user)
    options = webauthn.generate_registration_options(
        rp_id=expected(request)['expected_rp_id'],
        rp_name='漢字辞典',
        user_id=str(user.pk).encode(),
        user_name=user.get_username(),
        # Kept on the device, so that logging in needs no user name.
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(passkey.credential_id))
                             for passkey in Passkey.objects.filter(user=user)])
    return send_challenge(request, options, add_purpose(request))


@require_POST
def finish_add(request):
    data = read_json(request)
    try:
        result = verified(request, add_purpose(request), webauthn.verify_registration_response,
                          data.get('credential'))
    except Refused as e:
        return refuse(str(e))
    name = str(data.get('name', '')).strip()[:50] or 'パスキー'
    _, created = Passkey.objects.get_or_create(
        credential_id=bytes_to_base64url(result.credential_id),
        defaults={'user': request.user, 'name': name, 'public_key': result.credential_public_key,
                  'sign_count': result.sign_count})
    if not created:
        return refuse('このパスキーは登録済みです。')
    logger.info('passkey added for user %s', request.user.pk)
    messages.success(request, f'パスキー「{name}」を登録しました。')
    return JsonResponse({'url': resolve_url('passkeys:list')})


@require_POST
def remove(request, pk):
    passkey = get_object_or_404(Passkey, pk=pk, user=request.user)
    passkey.delete()
    logger.info('passkey removed for user %s', request.user.pk)
    messages.success(request, f'パスキー「{passkey.name}」を削除しました。')
    return redirect('passkeys:list')


@login_not_required
@require_POST
def begin_login(request):
    options = webauthn.generate_authentication_options(
        rp_id=expected(request)['expected_rp_id'], user_verification=UserVerificationRequirement.REQUIRED)
    return send_challenge(request, options, 'passkey-login')


@login_not_required
@require_POST
def finish_login(request):
    data = read_json(request)
    credential = data.get('credential')
    credential_id = credential.get('id') if isinstance(credential, dict) else None
    passkey = (Passkey.objects.select_related('user')
               .filter(credential_id=str(credential_id), user__is_active=True).first())
    if passkey is None:
        return refuse('このパスキーは登録されていません。')
    try:
        result = verified(request, 'passkey-login', webauthn.verify_authentication_response, credential,
                          credential_public_key=bytes(passkey.public_key),
                          credential_current_sign_count=passkey.sign_count)
    except Refused as e:
        return refuse(str(e))
    passkey.sign_count = result.new_sign_count
    passkey.last_used_at = timezone.now()
    passkey.save(update_fields=['sign_count', 'last_used_at'])
    login(request, passkey.user, backend='django.contrib.auth.backends.ModelBackend')
    logger.info('user %s logged in with a passkey', passkey.user_id)

    url = data.get('next')
    if not isinstance(url, str) or not url_has_allowed_host_and_scheme(
            url, {request.get_host()}, require_https=request.is_secure()):
        url = resolve_url(settings.LOGIN_REDIRECT_URL)
    response = JsonResponse({'url': url})
    response.delete_cookie(COOKIE, samesite='Strict')
    return response
