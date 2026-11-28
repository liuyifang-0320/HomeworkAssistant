<script setup>
import EmailAuthPage from './EmailAuthPage.vue'
import UsernameAuthPage from './UsernameAuthPage.vue'
import { auth } from './authClient'
</script>
<template><EmailAuthPage v-if="auth.authMethod === 'email'" /><UsernameAuthPage v-else /></template>
